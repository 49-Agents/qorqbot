package main

import (
	"context"
	"crypto/sha256"
	"database/sql"
	"encoding/hex"
	"errors"
	"io"
	"mime"
	"os"
	"path/filepath"
	"regexp"
	"strings"
	"sync"
	"syscall"
	"time"
	"unicode/utf8"

	"go.mau.fi/whatsmeow"
	"go.mau.fi/whatsmeow/proto/waE2E"
	"go.mau.fi/whatsmeow/types"
	"google.golang.org/protobuf/proto"
)

const maxSendMediaBytes = 2 << 30 // WhatsApp's own limit

type sendMediaInput struct {
	RequestID  string
	ChatID     string
	Kind       string
	FileSHA256 string
	Filename   string
	Mime       string
	Caption    string
}

// sendIndexKind gives the kind a reader sees: a voice note is audio.
func sendIndexKind(kind string) string {
	if kind == "voice" {
		return "audio"
	}
	return kind
}

var sendMediaHash = regexp.MustCompile(`^[0-9a-f]{64}$`)

var errBadSendKind = errors.New("kind must be image, video, audio, voice or document")

func (in sendMediaInput) validate() error {
	_, known := mediaKinds[sendIndexKind(in.Kind)]
	_, _, mimeErr := mime.ParseMediaType(in.Mime)
	switch {
	case (sendInput{ChatID: in.ChatID, Text: "x", RequestID: in.RequestID}).validate() != nil:
		return errors.New("chat_id must be an exact direct or group chat ID from whatsapp_read, with a valid request_id")
	case !known:
		return errBadSendKind
	case !sendMediaHash.MatchString(in.FileSHA256):
		return errors.New("file_sha256 must be 64 lowercase hex characters")
	case in.Filename == "" || len(in.Filename) > 255 || !utf8.ValidString(in.Filename) ||
		strings.ContainsFunc(in.Filename, func(r rune) bool { return r == '/' || isControlRune(r) }):
		return errors.New("filename must be 1 to 255 UTF-8 bytes without slashes or control characters")
	case len(in.Mime) > 255 || mimeErr != nil:
		return errors.New("mime must be a valid media type of at most 255 bytes")
	case !utf8.ValidString(in.Caption) || utf8.RuneCountInString(in.Caption) > 1024:
		return errors.New("caption must be at most 1024 UTF-8 characters")
	case sendIndexKind(in.Kind) == "audio" && in.Caption != "":
		return errors.New("audio cannot carry a caption")
	}
	return nil
}

// fingerprint is computed by the host too.
func (in sendMediaInput) fingerprint() string {
	return payloadFingerprint(in.ChatID, in.Kind, in.FileSHA256, in.Filename, in.Mime, in.Caption)
}

type mediaSender struct {
	mu      sync.Mutex // not the text lock: a long upload must not delay a text send
	text    *textSender
	dataDir string
}

func newMediaSender(text *textSender, dataDir string) *mediaSender {
	return &mediaSender{text: text, dataDir: dataDir}
}

func (s *mediaSender) send(ctx context.Context, in sendMediaInput) (sendResult, error) {
	if err := in.validate(); err != nil {
		return sendResult{}, err
	}
	s.mu.Lock()
	defer s.mu.Unlock()
	if err := ctx.Err(); err != nil {
		return sendResult{}, unavailableError("send request expired before processing; retry with the same request_id")
	}
	kind := sendIndexKind(in.Kind)
	rec, err := s.text.index.sendRecord(ctx, in.RequestID)
	if err == nil {
		if rec.fingerprint != in.fingerprint() {
			return sendResult{}, conflictError("request_id already belongs to a different file, recipient or caption")
		}
		return s.text.describe(ctx, rec, kind, in.Caption), nil
	} else if !errors.Is(err, sql.ErrNoRows) {
		return sendResult{}, unavailableError("cannot inspect send receipt; nothing was sent by this call")
	}
	if known, err := s.text.index.chatListed(ctx, in.ChatID); err != nil || !known {
		return sendResult{}, errors.New("recipient must be a chat listed by whatsapp_read (action chats)")
	}
	if !isOnline(s.text.client) {
		return sendResult{}, unavailableError("WhatsApp is disconnected; nothing was sent by this call")
	}
	var owner string
	if err = s.text.index.db.QueryRowContext(ctx, "SELECT value FROM metadata WHERE key='account'").Scan(&owner); err != nil || owner == "" {
		return sendResult{}, errors.New("index is not bound to a linked account; nothing was sent")
	}
	message, err := s.upload(ctx, in)
	if err != nil {
		return sendResult{}, err
	}
	if message == nil {
		return sendResult{}, errBadSendKind
	}
	rec = sendRecord{sendResult: sendResult{RequestID: in.RequestID, ChatID: in.ChatID, MessageID: s.text.client.GenerateMessageID(), State: "unknown"},
		fingerprint: in.fingerprint(), sender: owner}
	// Committed first, as for a text send.
	if s.text.index.exec(ctx, "INSERT INTO send_requests(request_id,fingerprint,chat_id,message_id,state,sender,created_at) VALUES(?,?,?,?,?,?,?)",
		rec.RequestID, rec.fingerprint, rec.ChatID, rec.MessageID, rec.State, rec.sender, time.Now().Unix()) != nil {
		return sendResult{}, unavailableError("could not reserve send request; nothing was sent by this call")
	}
	jid, _ := types.ParseJID(in.ChatID)
	sendCtx, cancel := context.WithTimeout(ctx, 20*time.Second)
	defer cancel()
	resp, sendErr := s.text.client.SendMessage(sendCtx, jid, message,
		whatsmeow.SendRequestExtra{ID: rec.MessageID, Timeout: 15 * time.Second, CheckPermissions: true})
	// Local writes go on even when the caller has gone.
	saveCtx, saveCancel := context.WithTimeout(context.WithoutCancel(ctx), 5*time.Second)
	defer saveCancel()
	if sendErr == nil && resp.ID == rec.MessageID && !resp.Timestamp.IsZero() {
		if !resp.Sender.IsEmpty() {
			rec.sender = resp.Sender.ToNonAD().String()
		}
		if s.text.index.exec(saveCtx, "UPDATE send_requests SET state='accepted',sender=?,sent_at=? WHERE request_id=?",
			rec.sender, resp.Timestamp.Unix(), rec.RequestID) == nil {
			rec.State, rec.SentAt = "accepted", resp.Timestamp.Unix()
		}
	}
	if saved, readErr := s.text.index.sendRecord(saveCtx, in.RequestID); readErr == nil {
		rec = saved
	}
	return s.text.describe(saveCtx, rec, kind, in.Caption), nil
}

// openOutbox opens the staged file of a validated hash: regular, not a link, and hashing to its name.
func (s *mediaSender) openOutbox(hash string) (*os.File, error) {
	path := filepath.Join(s.dataDir, "outbox", hash)
	staged, err := os.Lstat(path)
	if err != nil {
		return nil, errors.New("file missing")
	}
	unavailable := errors.New("file unavailable")
	if !staged.Mode().IsRegular() {
		return nil, unavailable
	}
	file, err := os.OpenFile(path, os.O_RDONLY|syscall.O_NOFOLLOW, 0)
	if err != nil {
		return nil, unavailable
	}
	reject := func(reason error) (*os.File, error) {
		file.Close()
		return nil, reason
	}
	tooLarge := errors.New("file is too large")
	opened, err := file.Stat()
	if err != nil || !os.SameFile(staged, opened) || !opened.Mode().IsRegular() {
		return reject(unavailable)
	}
	switch {
	case opened.Size() == 0:
		return reject(errors.New("file is empty"))
	case opened.Size() > maxSendMediaBytes:
		return reject(tooLarge)
	}
	digest := sha256.New()
	read, err := io.Copy(digest, io.LimitReader(file, maxSendMediaBytes+1))
	switch {
	case err != nil:
		return reject(unavailable)
	case read > maxSendMediaBytes:
		return reject(tooLarge)
	case hex.EncodeToString(digest.Sum(nil)) != hash:
		return reject(errors.New("file does not match its hash"))
	}
	if _, err = file.Seek(0, io.SeekStart); err != nil {
		return reject(unavailable)
	}
	return file, nil
}

// upload keeps the encrypted copy in a private temporary file and only reads the staged one.
func (s *mediaSender) upload(ctx context.Context, in sendMediaInput) (*waE2E.Message, error) {
	file, err := s.openOutbox(in.FileSHA256)
	if err != nil {
		return nil, err
	}
	defer file.Close()
	failed := unavailableError("file upload failed; nothing was sent by this call")
	dir := filepath.Join(s.dataDir, "tmp")
	if os.MkdirAll(dir, 0700) != nil {
		return nil, failed
	}
	temp, err := os.CreateTemp(dir, "upload-*")
	if err != nil {
		return nil, failed
	}
	defer os.Remove(temp.Name())
	defer temp.Close()
	uploaded, err := s.text.client.UploadReader(ctx, file, temp, mediaKinds[sendIndexKind(in.Kind)])
	if err != nil {
		return nil, failed
	}
	return sendMediaMessage(in, uploaded), nil
}

func sendMediaMessage(in sendMediaInput, u whatsmeow.UploadResponse) *waE2E.Message {
	url, path, size, kind := proto.String(u.URL), proto.String(u.DirectPath), proto.Uint64(u.FileLength), proto.String(in.Mime)
	var caption *string
	if in.Caption != "" {
		caption = proto.String(in.Caption)
	}
	switch in.Kind {
	case "image":
		return &waE2E.Message{ImageMessage: &waE2E.ImageMessage{URL: url, DirectPath: path, MediaKey: u.MediaKey,
			FileEncSHA256: u.FileEncSHA256, FileSHA256: u.FileSHA256, FileLength: size, Mimetype: kind, Caption: caption}}
	case "video":
		return &waE2E.Message{VideoMessage: &waE2E.VideoMessage{URL: url, DirectPath: path, MediaKey: u.MediaKey,
			FileEncSHA256: u.FileEncSHA256, FileSHA256: u.FileSHA256, FileLength: size, Mimetype: kind, Caption: caption}}
	case "document":
		name := proto.String(in.Filename)
		return &waE2E.Message{DocumentMessage: &waE2E.DocumentMessage{URL: url, DirectPath: path, MediaKey: u.MediaKey,
			FileEncSHA256: u.FileEncSHA256, FileSHA256: u.FileSHA256, FileLength: size, Mimetype: kind, Caption: caption,
			FileName: name, Title: name}}
	case "audio", "voice":
		return &waE2E.Message{AudioMessage: &waE2E.AudioMessage{URL: url, DirectPath: path, MediaKey: u.MediaKey,
			FileEncSHA256: u.FileEncSHA256, FileSHA256: u.FileSHA256, FileLength: size, Mimetype: kind, PTT: proto.Bool(in.Kind == "voice")}}
	}
	return nil
}
