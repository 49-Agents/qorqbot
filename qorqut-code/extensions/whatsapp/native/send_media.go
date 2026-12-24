package main

import (
	"context"
	"crypto/sha256"
	"database/sql"
	"encoding/hex"
	"encoding/json"
	"errors"
	"io"
	"mime"
	"os"
	"path/filepath"
	"regexp"
	"sync"
	"syscall"
	"time"
	"unicode/utf8"

	"go.mau.fi/whatsmeow"
	"go.mau.fi/whatsmeow/proto/waE2E"
	"go.mau.fi/whatsmeow/types"
	"google.golang.org/protobuf/proto"
)

// A file send names the file the host already staged in this data directory's outbox under its SHA-256. No path or file
// content crosses the managed socket; the host decides what may be sent, and this side only reads the one file whose hash
// the request names and checks that it still hashes to that value.
const (
	// WhatsApp refuses a single file above 2 GiB; the host's own per-kind limits are smaller and are not repeated here.
	maxSendMediaBytes = 2 << 30
	maxSendCaption    = 1024
	maxSendMimeBytes  = 255
)

// sendMediaInput is one requested file send after the route has taken the account reference out. Its fingerprint covers
// everything the owner approved: the recipient, the kind, the file's hash and name, its type and the caption.
type sendMediaInput struct {
	RequestID  string
	ChatID     string
	Kind       string
	FileSHA256 string
	Filename   string
	Mime       string
	Caption    string
}

// sendMediaType maps a requested kind to the WhatsApp media type the upload is encrypted for, reusing the reader's
// mapping for the four message kinds. A voice note is audio with the voice-note flag on the message, so both kinds
// upload as audio.
func sendMediaType(kind string) (whatsmeow.MediaType, bool) {
	if kind == "voice" {
		return whatsmeow.MediaAudio, true
	}
	mediaType, ok := mediaKinds[kind]
	return mediaType, ok
}

var sendMediaHash = regexp.MustCompile(`^[0-9a-f]{64}$`)

func (in sendMediaInput) validate() error {
	// The recipient and request ID follow the text send exactly, so a request the host may address to /managed/send is
	// also the only shape of chat ID a file send accepts.
	if (sendInput{ChatID: in.ChatID, Text: "x", RequestID: in.RequestID}).validate() != nil {
		return errors.New("chat_id must be an exact direct or group chat ID from whatsapp_read, with a valid request_id")
	}
	if _, ok := sendMediaType(in.Kind); !ok {
		return errors.New("kind must be image, video, audio, voice or document")
	}
	if !sendMediaHash.MatchString(in.FileSHA256) {
		return errors.New("file_sha256 must be 64 lowercase hex characters")
	}
	if !sendMediaFilename(in.Filename) {
		return errors.New("filename must be 1 to 255 UTF-8 bytes without slashes or control characters")
	}
	// The host owns which types are acceptable for a kind; this side checks only that the value is a media type.
	if len(in.Mime) > maxSendMimeBytes {
		return errors.New("mime must be a valid media type of at most 255 bytes")
	}
	if _, _, err := mime.ParseMediaType(in.Mime); err != nil {
		return errors.New("mime must be a valid media type of at most 255 bytes")
	}
	if !utf8.ValidString(in.Caption) || utf8.RuneCountInString(in.Caption) > maxSendCaption {
		return errors.New("caption must be at most 1024 UTF-8 characters")
	}
	if (in.Kind == "audio" || in.Kind == "voice") && in.Caption != "" {
		return errors.New("audio cannot carry a caption")
	}
	return nil
}

// sendMediaFilename keeps the host-chosen name only as plain text: valid UTF-8, 1 to 255 bytes, no path separator and no
// control characters, so it can never name another file or split a log line.
func sendMediaFilename(name string) bool {
	if name == "" || len(name) > 255 || !utf8.ValidString(name) {
		return false
	}
	for _, r := range name {
		if r == '/' || r < 0x20 || r == 0x7f {
			return false
		}
	}
	return true
}

// fingerprint is the receipt fingerprint of a file send: the same Go encoding the text fingerprint uses, over the six
// approved values. The host reimplements it and a vector test fails closed if the two ever disagree.
func (in sendMediaInput) fingerprint() string {
	body, _ := json.Marshal([]string{in.ChatID, in.Kind, in.FileSHA256, in.Filename, in.Mime, in.Caption})
	hash := sha256.Sum256(body)
	return hex.EncodeToString(hash[:])
}

// mediaSender sends one staged file under the text sender's receipt rules: a request is reserved durably before
// WhatsApp is contacted, a recorded request never sends again, and an unknown outcome is never replayed.
type mediaSender struct {
	mu      sync.Mutex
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
	// One file send at a time: the upload holds the whole staging copy in the data directory. Text sends keep their own
	// lock, so a long upload never delays a text send and vice versa.
	s.mu.Lock()
	defer s.mu.Unlock()
	if err := ctx.Err(); err != nil {
		return sendResult{}, unavailableError("send request expired before processing; retry with the same request_id")
	}
	rec, err := s.text.index.sendRecord(ctx, in.RequestID)
	if err == nil {
		if rec.fingerprint != in.fingerprint() {
			return sendResult{}, conflictError("request_id already belongs to a different file, recipient or caption")
		}
		return s.result(ctx, rec, in), nil
	} else if !errors.Is(err, sql.ErrNoRows) {
		return sendResult{}, unavailableError("cannot inspect send receipt; nothing was sent by this call")
	}
	if known, err := s.text.index.chatListed(ctx, in.ChatID); err != nil || !known {
		return sendResult{}, errors.New("recipient must be a chat listed by whatsapp_read (action chats)")
	}
	if s.text.client == nil || !s.text.client.IsConnected() || !s.text.client.IsLoggedIn() {
		return sendResult{}, unavailableError("WhatsApp is disconnected; nothing was sent by this call")
	}
	var owner string
	if err = s.text.index.db.QueryRowContext(ctx, "SELECT value FROM metadata WHERE key='account'").Scan(&owner); err != nil || owner == "" {
		return sendResult{}, errors.New("index is not bound to a linked account; nothing was sent")
	}
	file, err := s.openOutbox(in.FileSHA256)
	if err != nil {
		return sendResult{}, err
	}
	defer file.Close()
	mediaType, _ := sendMediaType(in.Kind)
	upload, err := s.upload(ctx, file, mediaType)
	if err != nil {
		// Nothing is reserved yet, so this is still a refusal: the host may retry the same request ID.
		return sendResult{}, unavailableError("file upload failed; nothing was sent by this call")
	}
	message := sendMediaMessage(in, upload)
	if message == nil {
		return sendResult{}, errors.New("kind must be image, video, audio, voice or document")
	}
	rec = sendRecord{sendResult: sendResult{RequestID: in.RequestID, ChatID: in.ChatID,
		MessageID: s.text.client.GenerateMessageID(), State: "unknown"}, fingerprint: in.fingerprint(), sender: owner}
	// Commit before any send, exactly as a text send does. A crash after this point is conservatively unknown, and the
	// next process never blindly replays it.
	_, err = s.text.index.db.ExecContext(ctx, `INSERT INTO send_requests
 (request_id,fingerprint,chat_id,message_id,state,sender,created_at) VALUES(?,?,?,?,?,?,?)`,
		rec.RequestID, rec.fingerprint, rec.ChatID, rec.MessageID, rec.State, rec.sender, time.Now().Unix())
	if err != nil {
		return sendResult{}, unavailableError("could not reserve send request; nothing was sent by this call")
	}
	jid, _ := types.ParseJID(in.ChatID)
	sendCtx, cancel := context.WithTimeout(ctx, 20*time.Second)
	defer cancel()
	resp, sendErr := s.text.client.SendMessage(sendCtx, jid, message,
		whatsmeow.SendRequestExtra{ID: rec.MessageID, Timeout: 15 * time.Second, CheckPermissions: true})
	// Persist the result even when the caller disconnected while waiting. This context only writes locally.
	saveCtx, saveCancel := context.WithTimeout(context.WithoutCancel(ctx), 5*time.Second)
	defer saveCancel()
	if sendErr == nil && resp.ID == rec.MessageID && !resp.Timestamp.IsZero() {
		if !resp.Sender.IsEmpty() {
			rec.sender = resp.Sender.ToNonAD().String()
		}
		_, err = s.text.index.db.ExecContext(saveCtx, `UPDATE send_requests SET state='accepted',sender=?,sent_at=? WHERE request_id=?`,
			rec.sender, resp.Timestamp.Unix(), rec.RequestID)
		if err == nil {
			rec.State, rec.SentAt = "accepted", resp.Timestamp.Unix()
		}
	}
	// A synced outgoing message may have resolved an uncertain outcome while SendMessage was waiting. Never overwrite
	// that evidence with an error.
	if saved, readErr := s.text.index.sendRecord(saveCtx, in.RequestID); readErr == nil {
		rec = saved
	}
	return s.result(saveCtx, rec, in), nil
}

// openOutbox opens the one file this request names. The path is built from the validated hash alone. A symlink or any
// other non-regular file is refused before it is opened, the opened file must be the same file that was just inspected,
// it must be nonempty and at most 2 GiB, and its content must hash to the requested value.
func (s *mediaSender) openOutbox(hash string) (*os.File, error) {
	path := filepath.Join(s.dataDir, "outbox", hash)
	staged, err := os.Lstat(path)
	if err != nil {
		return nil, errors.New("file missing")
	}
	if !staged.Mode().IsRegular() {
		return nil, errors.New("file unavailable")
	}
	file, err := os.OpenFile(path, os.O_RDONLY|syscall.O_NOFOLLOW, 0)
	if err != nil {
		return nil, errors.New("file unavailable")
	}
	opened, err := file.Stat()
	if err != nil || !os.SameFile(staged, opened) || !opened.Mode().IsRegular() {
		file.Close()
		return nil, errors.New("file unavailable")
	}
	switch {
	case opened.Size() == 0:
		file.Close()
		return nil, errors.New("file is empty")
	case opened.Size() > maxSendMediaBytes:
		file.Close()
		return nil, errors.New("file is too large")
	}
	digest := sha256.New()
	read, err := io.Copy(digest, io.LimitReader(file, maxSendMediaBytes+1))
	if err != nil {
		file.Close()
		return nil, errors.New("file unavailable")
	}
	if read > maxSendMediaBytes {
		file.Close()
		return nil, errors.New("file is too large")
	}
	if hex.EncodeToString(digest.Sum(nil)) != hash {
		file.Close()
		return nil, errors.New("file does not match its hash")
	}
	if _, err = file.Seek(0, io.SeekStart); err != nil {
		file.Close()
		return nil, errors.New("file unavailable")
	}
	return file, nil
}

// upload encrypts and uploads the staged file. The encrypted copy stays in a private temporary file under this data
// directory and is removed afterwards, whether the upload succeeded or not; the staged file itself is only read.
func (s *mediaSender) upload(ctx context.Context, file *os.File, mediaType whatsmeow.MediaType) (whatsmeow.UploadResponse, error) {
	dir := filepath.Join(s.dataDir, "tmp")
	if err := os.MkdirAll(dir, 0700); err != nil {
		return whatsmeow.UploadResponse{}, err
	}
	temp, err := os.CreateTemp(dir, "upload-*")
	if err != nil {
		return whatsmeow.UploadResponse{}, err
	}
	defer os.Remove(temp.Name())
	defer temp.Close()
	return s.text.client.UploadReader(ctx, file, temp, mediaType)
}

// sendMediaMessage builds the WhatsApp message for an uploaded file. A document carries its name as both file name and
// title; an image, video or document carries the caption only when there is one; an audio message has no caption field,
// so a voice note is audio with the voice-note flag set.
func sendMediaMessage(in sendMediaInput, upload whatsmeow.UploadResponse) *waE2E.Message {
	url, directPath := proto.String(upload.URL), proto.String(upload.DirectPath)
	length := proto.Uint64(upload.FileLength)
	mimetype := proto.String(in.Mime)
	switch in.Kind {
	case "image":
		message := &waE2E.ImageMessage{URL: url, DirectPath: directPath, MediaKey: upload.MediaKey,
			FileEncSHA256: upload.FileEncSHA256, FileSHA256: upload.FileSHA256, FileLength: length, Mimetype: mimetype}
		if in.Caption != "" {
			message.Caption = proto.String(in.Caption)
		}
		return &waE2E.Message{ImageMessage: message}
	case "video":
		message := &waE2E.VideoMessage{URL: url, DirectPath: directPath, MediaKey: upload.MediaKey,
			FileEncSHA256: upload.FileEncSHA256, FileSHA256: upload.FileSHA256, FileLength: length, Mimetype: mimetype}
		if in.Caption != "" {
			message.Caption = proto.String(in.Caption)
		}
		return &waE2E.Message{VideoMessage: message}
	case "document":
		message := &waE2E.DocumentMessage{URL: url, DirectPath: directPath, MediaKey: upload.MediaKey,
			FileEncSHA256: upload.FileEncSHA256, FileSHA256: upload.FileSHA256, FileLength: length, Mimetype: mimetype,
			FileName: proto.String(in.Filename), Title: proto.String(in.Filename)}
		if in.Caption != "" {
			message.Caption = proto.String(in.Caption)
		}
		return &waE2E.Message{DocumentMessage: message}
	case "audio", "voice":
		return &waE2E.Message{AudioMessage: &waE2E.AudioMessage{URL: url, DirectPath: directPath,
			MediaKey: upload.MediaKey, FileEncSHA256: upload.FileEncSHA256, FileSHA256: upload.FileSHA256,
			FileLength: length, Mimetype: mimetype, PTT: proto.Bool(in.Kind == "voice")}}
	}
	return nil
}

// result settles a file receipt the way the text sender settles a text one. An accepted send is indexed with its kind
// and caption when the ordinary message index has no entry yet; a missing entry is repaired, never replaced.
func (s *mediaSender) result(ctx context.Context, rec sendRecord, in sendMediaInput) sendResult {
	if rec.State == "accepted" {
		// A hidden chat stores nothing and a send-only chat keeps only its receipt: neither gets a repaired entry.
		indexed := s.text.index.privacy.lookup(rec.ChatID) == modeVisible
		if indexed {
			err := s.text.index.db.QueryRowContext(ctx, "SELECT EXISTS(SELECT 1 FROM messages WHERE chat_id=? AND id=?)", rec.ChatID, rec.MessageID).Scan(&rec.Indexed)
			if err == nil && !rec.Indexed {
				m := message{ChatID: rec.ChatID, ID: rec.MessageID, Sender: rec.sender, FromMe: true,
					SentAt: rec.SentAt, Kind: mediaIndexKind(in.Kind), Text: in.Caption, State: "active", Source: "live", version: rec.SentAt * 1000}
				rec.Indexed = s.text.index.put(ctx, m) == nil
			}
		}
		rec.Detail = "Accepted by WhatsApp or observed in a synced outgoing message; this does not confirm recipient delivery or reading."
		if !rec.Indexed && indexed {
			rec.Detail += " Local indexing failed; retry the identical request to repair it without sending again."
		}
	} else {
		rec.Detail = "Send outcome is unknown. This request will not be sent again automatically. Reuse the same request_id and arguments to check it; do not create a new ID to retry an uncertain send."
	}
	return rec.sendResult
}

// mediaIndexKind names an outgoing file the way the reader names an incoming one. A voice note is indexed as audio,
// which is the kind the reader gives it; the voice-note flag itself is not part of the message index.
func mediaIndexKind(kind string) string {
	if kind == "voice" {
		return "audio"
	}
	return kind
}
