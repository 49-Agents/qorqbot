package main

import (
	"cmp"
	"context"
	"errors"
	"flag"
	"fmt"
	"log"
	"net"
	"net/http"
	"os"
	"os/signal"
	"path/filepath"
	"syscall"
	"time"

	"github.com/modelcontextprotocol/go-sdk/mcp"
	"github.com/skip2/go-qrcode"
	"go.mau.fi/whatsmeow"
	"go.mau.fi/whatsmeow/store/sqlstore"
	waLog "go.mau.fi/whatsmeow/util/log"
)

func privateDir(path string) error {
	if !filepath.IsAbs(path) {
		return errors.New("directories must be absolute")
	}
	if err := os.MkdirAll(path, 0700); err != nil {
		return err
	}
	info, err := os.Lstat(path)
	if err != nil {
		return err
	}
	// IsDir too: on macOS a symlink can itself have mode 0700.
	if !info.IsDir() || info.Mode().Perm()&0077 != 0 {
		return errors.New("connector directories must be real, private directories (mode 0700)")
	}
	return nil
}

func writeQR(path string, code string) error {
	png, err := qrcode.Encode(code, qrcode.Medium, 384)
	if err != nil {
		return err
	}
	f, err := os.CreateTemp(filepath.Dir(path), ".pair-*.png")
	if err != nil {
		return err
	}
	defer os.Remove(f.Name())
	_, err = f.Write(png)
	if err = cmp.Or(err, f.Close()); err != nil {
		return err
	}
	return os.Rename(f.Name(), path)
}

func removeQR(path string) error {
	if err := os.Remove(path); !errors.Is(err, os.ErrNotExist) {
		return err
	}
	return nil
}

type managedSend struct{ socket, secretFile string }

func (m managedSend) enabled() bool { return m.socket != "" }

func listenPrivate(path, name string, handler http.Handler, failed chan<- error) (stop func(), err error) {
	listener, err := net.Listen("unix", path)
	if err != nil {
		return nil, fmt.Errorf("cannot bind %s socket (a stale socket requires operator inspection): %w", name, err)
	}
	if err = os.Chmod(path, 0600); err != nil {
		listener.Close()
		return nil, err
	}
	server := &http.Server{Handler: handler, ReadHeaderTimeout: 5 * time.Second, WriteTimeout: 35 * time.Second, IdleTimeout: 30 * time.Second}
	go func() { failed <- server.Serve(listener) }()
	return func() {
		server.Close()
		listener.Close()
	}, nil
}

func serve(ctx context.Context, dataDir, socket, privacyFile string, pair, pairOnly, enableSend bool, managed managedSend) error {
	if err := privateDir(dataDir); err != nil {
		return err
	}
	if err := privateDir(filepath.Dir(socket)); err != nil {
		return err
	}
	var secret []byte
	if managed.enabled() {
		err := privateDir(filepath.Dir(managed.socket))
		if err == nil {
			secret, err = loadManagedSecret(managed.secretFile)
		}
		if err != nil {
			return err
		}
	}
	lock, err := os.OpenFile(filepath.Join(dataDir, "reader.lock"), os.O_CREATE|os.O_RDWR, 0600)
	if err != nil {
		return err
	}
	defer lock.Close()
	if syscall.Flock(int(lock.Fd()), syscall.LOCK_EX|syscall.LOCK_NB) != nil {
		return errors.New("another reader owns this data directory")
	}
	defer syscall.Flock(int(lock.Fd()), syscall.LOCK_UN)
	qrPath := filepath.Join(dataDir, "pair.png")
	if err = removeQR(qrPath); err != nil {
		return err
	}
	defer os.Remove(qrPath)
	idx, err := openIndex(filepath.Join(dataDir, "messages.sqlite3"))
	if err != nil {
		return err
	}
	defer idx.db.Close()
	// Both library loggers stay silent: they would print phone numbers and LIDs.
	container, err := sqlstore.New(ctx, "sqlite3", sqliteURL(filepath.Join(dataDir, "session.sqlite3")), waLog.Noop)
	if err != nil {
		return err
	}
	defer container.Close()
	device, err := container.GetFirstDevice(ctx)
	if err != nil {
		return err
	}
	if device.ID == nil && !pair {
		return errors.New("account is not linked; operator must run serve with --pair")
	}
	if managed.enabled() && device.ID == nil {
		return errors.New("managed sending requires an already linked account; pair it first without managed sending")
	}
	if device.ID != nil {
		if err = idx.bindAccount(ctx, device.ID.ToNonAD().String()); err != nil {
			return err
		}
		if pairOnly {
			log.Print("WhatsApp is already linked; no new pairing requested")
			return nil
		}
	}
	client := whatsmeow.NewClient(device, waLog.Noop)
	client.InitialAutoReconnect = true
	client.SetMediaHTTPClient(cappedMediaClient()) // else a download is read whole before its size is seen
	r := &receiver{ctx: ctx, index: idx, client: client, media: client, groups: client, managedSend: managed.enabled(),
		privacyPath: privacyFile, fatal: make(chan error, 1)}
	idx.chatMode = r.mode
	if privacyFile != "" {
		// Unusable rules must stop the start before any socket exists.
		if err = r.loadPrivacy(ctx, privacyFile); err != nil {
			return err
		}
	}
	if enableSend {
		r.writer = &textSender{index: idx, client: client}
	}
	defer r.stop()
	client.AddEventHandler(r.event)
	// SIGHUP reloads the rules and must never end the process.
	hup := make(chan os.Signal, 1)
	signal.Notify(hup, syscall.SIGHUP)
	defer signal.Stop(hup)
	var qr <-chan whatsmeow.QRChannelItem
	if device.ID == nil {
		if qr, err = client.GetQRChannel(ctx); err != nil {
			return err
		}
	}
	serverErrors := make(chan error, 2)
	stop, err := listenPrivate(socket, "reader", connectorHandler(r), serverErrors)
	if err != nil {
		return err
	}
	defer stop()
	if managed.enabled() {
		// A socket of its own: the read socket never gains a send path.
		sender := newManagedSender(secret, &textSender{index: idx, client: client}, dataDir)
		stopManaged, err := listenPrivate(managed.socket, "managed send", managedHandler(sender), serverErrors)
		if err != nil {
			return err
		}
		defer stopManaged()
	}
	if err = client.Connect(); err != nil {
		return err
	}
	defer client.Disconnect()
	log.Printf("Personal WhatsApp connector started; text sending enabled=%t managed=%t; no mark-read interface", enableSend, managed.enabled())
	for {
		select {
		case <-ctx.Done():
			if pairOnly {
				return ctx.Err()
			}
			return nil
		case err := <-r.fatal:
			return err
		case <-hup:
			r.reloadPrivacy(ctx)
		case err := <-serverErrors:
			return err
		case item, ok := <-qr:
			if !ok {
				qr = nil
				continue
			}
			switch item.Event {
			case "code":
				if err = writeQR(qrPath, item.Code); err != nil {
					return err
				}
				log.Printf("Scan the private QR image at %s using WhatsApp > Settings > Linked Devices (expires in %s)", qrPath, item.Timeout)
			case "success":
				if err = removeQR(qrPath); err != nil {
					return err
				}
				log.Print("WhatsApp linked; waiting for received history and messages")
				if pairOnly {
					return nil
				}
			default:
				return fmt.Errorf("pairing ended (%s); restart the operator pairing command", item.Event)
			}
		}
	}
}

func run(ctx context.Context, args []string) error {
	if len(args) == 0 {
		return errors.New("usage: whatsapp-personal serve --data-dir PATH --socket PATH [--privacy-file PATH] [--pair | --enable-send | --managed-send-socket PATH --managed-send-secret-file PATH] | mcp --socket PATH")
	}
	var dataDir, socket, privacyFile string
	var pair, pairOnly, enableSend bool
	var managed managedSend
	fs := flag.NewFlagSet(args[0], flag.ContinueOnError)
	fs.StringVar(&socket, "socket", "", "absolute local read socket path")
	fs.BoolVar(&enableSend, "enable-send", false, "enable plain-text sending to chats listed by whatsapp_read (action chats)")
	switch args[0] {
	case "serve":
		fs.StringVar(&dataDir, "data-dir", "", "private persistent directory outside source/release trees")
		fs.StringVar(&privacyFile, "privacy-file", "", "absolute path of the owner's chat privacy rules; reloaded on SIGHUP")
		fs.BoolVar(&pair, "pair", false, "operator-only QR pairing when unlinked")
		fs.BoolVar(&pairOnly, "pair-only", false, "exit after pairing; requires --pair")
		fs.StringVar(&managed.socket, "managed-send-socket", "", "absolute private socket for host-managed, authenticated sending; exclusive with --enable-send")
		fs.StringVar(&managed.secretFile, "managed-send-secret-file", "", "absolute operator-created HMAC secret file (mode 0600) for --managed-send-socket")
	case "mcp":
	default:
		return errors.New("expected serve or mcp")
	}
	if err := fs.Parse(args[1:]); err != nil {
		return err
	}
	switch {
	case fs.NArg() != 0 || !filepath.IsAbs(socket):
		return errors.New("an absolute --socket path is required; positional arguments are not accepted")
	case args[0] == "mcp":
		return newMCPServer(socket, enableSend).Run(ctx, &mcp.StdioTransport{})
	case pairOnly && !pair:
		return errors.New("--pair-only requires --pair")
	case pairOnly && enableSend:
		return errors.New("--pair-only cannot enable sending")
	case privacyFile != "" && !filepath.IsAbs(privacyFile):
		return errors.New("--privacy-file must be an absolute path")
	case (managed.socket == "") != (managed.secretFile == ""):
		return errors.New("--managed-send-socket and --managed-send-secret-file are required together")
	case !managed.enabled():
	case enableSend:
		return errors.New("--managed-send-socket cannot be combined with --enable-send")
	case pair || pairOnly:
		return errors.New("managed sending cannot be combined with pairing")
	case !filepath.IsAbs(managed.socket) || !filepath.IsAbs(managed.secretFile) || filepath.Clean(managed.socket) == filepath.Clean(socket):
		return errors.New("managed send needs its own absolute socket and an absolute secret file path")
	}
	return serve(ctx, dataDir, socket, privacyFile, pair, pairOnly, enableSend, managed)
}

func main() {
	syscall.Umask(0077) // before any database or socket is created
	ctx, cancel := signal.NotifyContext(context.Background(), os.Interrupt, syscall.SIGTERM)
	defer cancel()
	if err := run(ctx, os.Args[1:]); err != nil {
		log.Print(err)
		os.Exit(1)
	}
}
