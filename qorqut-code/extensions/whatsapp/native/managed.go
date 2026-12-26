package main

import (
	"bytes"
	"context"
	"crypto/hmac"
	"crypto/rand"
	"crypto/sha256"
	"database/sql"
	"encoding/hex"
	"encoding/json"
	"errors"
	"fmt"
	"io"
	"net/http"
	"os"
	"path/filepath"
	"strconv"
	"syscall"
	"time"
)

const (
	managedTimeHeader   = "X-Qorqut-Timestamp"
	managedSigHeader    = "X-Qorqut-Signature"
	managedMediaTimeout = 240 * time.Second // the upload happens before the answer
)

func loadManagedSecret(path string) ([]byte, error) {
	if !filepath.IsAbs(path) {
		return nil, errors.New("the managed send secret path must be absolute")
	}
	unavailable := errors.New("the managed send secret file is unavailable")
	badSize := errors.New("the managed send secret must be 32 to 4096 bytes")
	info, err := os.Lstat(path)
	if err != nil {
		return nil, unavailable
	}
	stat, ok := info.Sys().(*syscall.Stat_t)
	if !info.Mode().IsRegular() || info.Mode().Perm()&0177 != 0 || !ok || int(stat.Uid) != os.Getuid() {
		return nil, errors.New("the managed send secret must be a regular file owned by this user with mode 0600")
	}
	if info.Size() < 32 || info.Size() > 4097 {
		return nil, badSize
	}
	secret, err := os.ReadFile(path)
	if err != nil {
		return nil, unavailable
	}
	if secret = bytes.TrimSuffix(secret, []byte("\n")); len(secret) < 32 || len(secret) > 4096 {
		return nil, badSize
	}
	return secret, nil
}

func managedSignature(secret []byte, method string, path string, timestamp string, body []byte) []byte {
	mac := hmac.New(sha256.New, secret)
	fmt.Fprintf(mac, "qorqut-whatsapp-managed/v1\n%s\n%s\n%s\n%x\n", method, path, timestamp, sha256.Sum256(body))
	return mac.Sum(nil)
}

func authenticated(secret []byte, req *http.Request, body []byte, now time.Time) bool {
	stamp := req.Header.Get(managedTimeHeader)
	seconds, err := strconv.ParseInt(stamp, 10, 64)
	if err != nil || now.Sub(time.Unix(seconds, 0)).Abs() > time.Minute {
		return false
	}
	supplied, err := hex.DecodeString(req.Header.Get(managedSigHeader))
	return err == nil && hmac.Equal(supplied, managedSignature(secret, req.Method, req.URL.Path, stamp, body))
}

// accountRef is the account identity the host stores, so its derivation must not change.
func (s *index) accountRef(ctx context.Context) (string, error) {
	account, err := s.meta(ctx, "account")
	if err != nil || account == "" {
		return "", errors.New("index is not bound to a linked account")
	}
	salt, err := s.meta(ctx, "account_salt")
	if errors.Is(err, sql.ErrNoRows) {
		raw := make([]byte, 32)
		if _, err = rand.Read(raw); err != nil {
			return "", err
		}
		if err = s.exec(ctx, "INSERT OR IGNORE INTO metadata(key,value) VALUES('account_salt',?)", hex.EncodeToString(raw)); err == nil {
			salt, err = s.meta(ctx, "account_salt")
		}
	}
	if err != nil {
		return "", err
	}
	sum := sha256.Sum256([]byte("qorqut-whatsapp-account/v1\x00" + salt + "\x00" + account + "\x00"))
	return hex.EncodeToString(sum[:]), nil
}

type managedSendMediaInput struct {
	RequestID  string `json:"request_id"`
	AccountRef string `json:"account_ref"`
	ChatID     string `json:"chat_id"`
	Kind       string `json:"kind"`
	FileSHA256 string `json:"file_sha256"`
	Filename   string `json:"filename"`
	Mime       string `json:"mime"`
	Caption    string `json:"caption"`
}

type managedReceipt struct {
	RequestID   string `json:"request_id"`
	ChatID      string `json:"chat_id"`
	MessageID   string `json:"message_id"`
	State       string `json:"state"`
	SentAt      int64  `json:"sent_at,omitempty"`
	Indexed     bool   `json:"indexed"`
	AccountRef  string `json:"account_ref"`
	Fingerprint string `json:"fingerprint"`
}

// lookup never reserves, sends or repairs.
func (s *textSender) lookup(ctx context.Context, requestID string) (sendRecord, bool, error) {
	s.mu.Lock()
	defer s.mu.Unlock()
	rec, err := s.index.sendRecord(ctx, requestID)
	switch {
	case errors.Is(err, sql.ErrNoRows):
		return sendRecord{}, false, nil
	case err != nil:
		return sendRecord{}, false, errors.New("cannot inspect send receipt")
	case rec.State == "accepted":
		rec.Indexed, _ = s.index.stored(ctx, rec.ChatID, rec.MessageID)
	}
	return rec, true, nil
}

type managedSender struct {
	secret []byte
	writer *textSender
	media  *mediaSender
	now    func() time.Time
	settle func(ctx context.Context, requestID string) (sendRecord, bool, error) // writer.lookup, replaceable
}

func newManagedSender(secret []byte, writer *textSender, dataDir string) *managedSender {
	return &managedSender{secret, writer, newMediaSender(writer, dataDir), time.Now, writer.lookup}
}

// managedRefusal says "sent":false, so it is only for what happens before anything can have been sent.
func managedRefusal(status int, message string) (int, any) {
	return status, map[string]any{"error": message, "sent": false}
}

// managedRoute decodes the body strictly before handling it; each route returns a status and a JSON body.
func managedRoute[In any](handle func(context.Context, In, string) (int, any)) func(context.Context, []byte, string) (int, any) {
	return func(ctx context.Context, body []byte, ref string) (int, any) {
		var in In
		if !decodeStrict(bytes.NewReader(body), &in) {
			return managedRefusal(http.StatusBadRequest, "invalid request")
		}
		return handle(ctx, in, ref)
	}
}

func managedHandler(m *managedSender) http.Handler {
	routes := map[string]func(context.Context, []byte, string) (int, any){
		"/managed/account":    managedRoute(m.account),
		"/managed/chat":       managedRoute(m.chat),
		"/managed/send":       managedRoute(m.sendText),
		"/managed/send-media": managedRoute(m.sendFile),
		"/managed/receipt":    managedRoute(m.receipt),
	}
	return http.HandlerFunc(func(w http.ResponseWriter, req *http.Request) {
		w.Header().Set("Cache-Control", "no-store")
		w.Header().Set("Content-Type", "application/json")
		status, answer := func() (int, any) {
			route, ok := routes[req.URL.Path]
			if !ok || req.URL.RawQuery != "" {
				return managedRefusal(http.StatusNotFound, "not found")
			}
			if req.Method != http.MethodPost {
				return managedRefusal(http.StatusMethodNotAllowed, "method not allowed")
			}
			timeout := 25 * time.Second
			if req.URL.Path == "/managed/send-media" {
				timeout = managedMediaTimeout
				// Past the server's write limit.
				_ = http.NewResponseController(w).SetWriteDeadline(time.Now().Add(timeout + 20*time.Second))
			}
			body, err := io.ReadAll(limitedBody(w, req))
			if err != nil {
				return managedRefusal(http.StatusBadRequest, "invalid request")
			}
			// Nothing is decoded before the caller is authenticated.
			if !authenticated(m.secret, req, body, m.now()) {
				return managedRefusal(http.StatusUnauthorized, "unauthorized")
			}
			ctx, cancel := context.WithTimeout(req.Context(), timeout)
			defer cancel()
			ref, err := m.writer.index.accountRef(ctx)
			if err != nil {
				return managedRefusal(http.StatusServiceUnavailable, "account unavailable")
			}
			return route(ctx, body, ref)
		}()
		w.WriteHeader(status)
		json.NewEncoder(w).Encode(answer)
	})
}

func (m *managedSender) account(_ context.Context, _ struct{}, ref string) (int, any) {
	return http.StatusOK, map[string]any{"account_ref": ref, "connected": isOnline(m.writer.client), "managed_send": true}
}

// chat previews a recipient; an unknown and a hidden chat get the same answer.
func (m *managedSender) chat(ctx context.Context, in struct {
	ChatID string `json:"chat_id"`
}, _ string) (int, any) {
	if (sendInput{ChatID: in.ChatID, Text: "x", RequestID: "x"}).validate() != nil {
		return managedRefusal(http.StatusBadRequest, "invalid request")
	}
	var name string
	known, err := m.writer.index.chatListed(ctx, in.ChatID)
	if err == nil && known {
		if err = m.writer.index.db.QueryRowContext(ctx, "SELECT name FROM chats WHERE id=?", in.ChatID).Scan(&name); errors.Is(err, sql.ErrNoRows) {
			err = nil
		}
	}
	if err != nil {
		return managedRefusal(http.StatusServiceUnavailable, "index query failed")
	}
	return http.StatusOK, map[string]any{"known": known, "name": name}
}

func (m *managedSender) receipt(ctx context.Context, in struct {
	RequestID  string `json:"request_id"`
	AccountRef string `json:"account_ref"`
}, ref string) (int, any) {
	if !sendRequestID.MatchString(in.RequestID) {
		return managedRefusal(http.StatusBadRequest, "invalid request")
	}
	if in.AccountRef != ref {
		return managedRefusal(http.StatusConflict, "account mismatch")
	}
	rec, found, err := m.writer.lookup(ctx, in.RequestID)
	switch {
	case err != nil:
		return managedRefusal(http.StatusServiceUnavailable, err.Error())
	case !found:
		return http.StatusOK, map[string]any{"found": false}
	}
	return foundReceipt(rec, ref)
}

func foundReceipt(rec sendRecord, ref string) (int, any) {
	return http.StatusOK, map[string]any{"found": true, "receipt": managedReceipt{RequestID: rec.RequestID, ChatID: rec.ChatID,
		MessageID: rec.MessageID, State: rec.State, SentAt: rec.SentAt, Indexed: rec.Indexed, AccountRef: ref, Fingerprint: rec.fingerprint}}
}

func (m *managedSender) sendText(ctx context.Context, in struct {
	sendInput
	AccountRef string `json:"account_ref"`
}, ref string) (int, any) {
	return m.deliver(ctx, ref, in.AccountRef, in.validate(), func() (sendResult, error) { return m.writer.send(ctx, in.sendInput) })
}

func (m *managedSender) sendFile(ctx context.Context, in managedSendMediaInput, ref string) (int, any) {
	file := sendMediaInput{RequestID: in.RequestID, ChatID: in.ChatID, Kind: in.Kind, FileSHA256: in.FileSHA256,
		Filename: in.Filename, Mime: in.Mime, Caption: in.Caption}
	return m.deliver(ctx, ref, in.AccountRef, file.validate(), func() (sendResult, error) { return m.media.send(ctx, file) })
}

// deliver runs a valid send for the named account and answers with its receipt. Every error of send
// precedes the reservation, so it is a refusal.
func (m *managedSender) deliver(ctx context.Context, ref, named string, invalid error, send func() (sendResult, error)) (int, any) {
	if invalid != nil {
		return managedRefusal(http.StatusBadRequest, invalid.Error())
	}
	if named != ref {
		return managedRefusal(http.StatusConflict, "account mismatch")
	}
	result, err := send()
	var unavailable unavailableError
	var conflict conflictError
	switch {
	case err == nil:
	case errors.As(err, &unavailable):
		return managedRefusal(http.StatusServiceUnavailable, err.Error())
	case errors.As(err, &conflict):
		return managedRefusal(http.StatusConflict, err.Error())
	default:
		return managedRefusal(http.StatusBadRequest, err.Error())
	}
	// The message may be out: an unreadable receipt is no refusal, and the host has to look it up.
	rec, found, err := m.settle(context.WithoutCancel(ctx), result.RequestID)
	if err != nil || !found {
		return http.StatusInternalServerError, map[string]any{"error": "send receipt unavailable", "outcome": "unknown"}
	}
	return foundReceipt(rec, ref)
}

func decodeStrict(body io.Reader, target any) bool {
	decoder := json.NewDecoder(body)
	decoder.DisallowUnknownFields()
	return decoder.Decode(target) == nil && decoder.Decode(new(any)) == io.EOF
}
