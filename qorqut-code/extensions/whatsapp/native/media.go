package main

import (
	"context"
	"database/sql"
	"encoding/json"
	"errors"
	"io"
	"math"
	"net/http"
	"net/url"
	"regexp"
	"strconv"
	"strings"
	"time"
	"unicode/utf8"

	"go.mau.fi/whatsmeow"
)

// Media files are opened only on request: nothing is downloaded when a message arrives. To open one later, the index
// keeps, for each ordinary image, audio, video or document message, where WhatsApp stores the file, its media key and its
// hashes. These details are private to this process: no read action returns them, nothing logs them, and the only thing
// that leaves is the decrypted file on the read socket's /media route. A message that extract marks view-once or
// ephemeral never gets a row.
const (
	maxMediaBytes = 25 * 1024 * 1024
	// The encrypted file is a little larger than the file: up to 16 bytes of padding and a 10 byte check value.
	maxEncryptedMediaBytes = maxMediaBytes + 64
	mediaTimeout           = 60 * time.Second
)

// mediaKinds names the message kinds that carry a file, with the WhatsApp key type each one is encrypted under.
var mediaKinds = map[string]whatsmeow.MediaType{
	"image":    whatsmeow.MediaImage,
	"audio":    whatsmeow.MediaAudio,
	"video":    whatsmeow.MediaVideo,
	"document": whatsmeow.MediaDocument,
}

type mediaDetails struct {
	Kind          string
	MimeType      string
	FileLength    int64
	FileName      string
	Voice         bool
	Seconds       int64
	MediaType     string
	DirectPath    string
	MediaKey      []byte
	FileEncSHA256 []byte
	FileSHA256    []byte
}

var mimePattern = regexp.MustCompile(`(?i)^[a-z0-9][a-z0-9!#$&^_.+-]*/[a-z0-9][a-z0-9!#$&^_.+-]*(; ?[a-z0-9_-]+=[a-z0-9._+-]+)*$`)

func cleanMimeType(value string) string {
	if len(value) > 100 || !mimePattern.MatchString(value) {
		return ""
	}
	return value
}

// cleanFileName keeps a sender-chosen file name only as text: no control characters, valid UTF-8, at most 255 bytes.
func cleanFileName(value string) string {
	if !utf8.ValidString(value) {
		return ""
	}
	value = strings.Map(func(r rune) rune {
		if r < 0x20 || r == 0x7f {
			return -1
		}
		return r
	}, value)
	for len(value) > 255 {
		_, size := utf8.DecodeLastRuneInString(value)
		value = value[:len(value)-size]
	}
	return value
}

// newMediaDetails returns what is needed to open one message's file, or nil when the message does not carry all of it
// (such a message is later reported as opened before files could be opened).
func newMediaDetails(kind string, file whatsmeow.DownloadableMessage, mime string, length uint64, name string, voice bool, seconds uint32) *mediaDetails {
	mediaType, ok := mediaKinds[kind]
	if !ok || file.GetDirectPath() == "" || len(file.GetMediaKey()) == 0 || len(file.GetFileEncSHA256()) == 0 || len(file.GetFileSHA256()) == 0 {
		return nil
	}
	if length > math.MaxInt64 {
		length = math.MaxInt64
	}
	return &mediaDetails{Kind: kind, MimeType: cleanMimeType(mime), FileLength: int64(length), FileName: cleanFileName(name), Voice: voice,
		Seconds: int64(seconds), MediaType: string(mediaType), DirectPath: file.GetDirectPath(),
		MediaKey:      append([]byte(nil), file.GetMediaKey()...),
		FileEncSHA256: append([]byte(nil), file.GetFileEncSHA256()...),
		FileSHA256:    append([]byte(nil), file.GetFileSHA256()...)}
}

// putMedia keeps the stored media row in step with the message row it belongs to. It runs in the same transaction as
// put, after the message row is written. A message that is not active (deleted for everyone, or hidden because it is
// view-once or ephemeral) has no row; an edit that carries no details leaves the earlier row in place.
func putMedia(ctx context.Context, tx *sql.Tx, m message) error {
	var state string
	if err := tx.QueryRowContext(ctx, "SELECT state FROM messages WHERE chat_id=? AND id=?", m.ChatID, m.ID).Scan(&state); err != nil {
		return err
	}
	if state != "active" {
		_, err := tx.ExecContext(ctx, "DELETE FROM media WHERE chat_id=? AND message_id=?", m.ChatID, m.ID)
		return err
	}
	d := m.media
	if d == nil {
		return nil
	}
	_, err := tx.ExecContext(ctx, `INSERT INTO media
 (chat_id,message_id,kind,mime_type,file_length,file_name,voice,seconds,media_type,direct_path,media_key,file_enc_sha256,file_sha256)
 VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?) ON CONFLICT(chat_id,message_id) DO UPDATE SET
 kind=excluded.kind,mime_type=excluded.mime_type,file_length=excluded.file_length,file_name=excluded.file_name,
 voice=excluded.voice,seconds=excluded.seconds,media_type=excluded.media_type,direct_path=excluded.direct_path,
 media_key=excluded.media_key,file_enc_sha256=excluded.file_enc_sha256,file_sha256=excluded.file_sha256`,
		m.ChatID, m.ID, d.Kind, d.MimeType, d.FileLength, d.FileName, d.Voice, d.Seconds, d.MediaType, d.DirectPath,
		d.MediaKey, d.FileEncSHA256, d.FileSHA256)
	return err
}

// mediaOf returns the stored kind and state of one message and its media details when it has any.
func (s *index) mediaOf(ctx context.Context, chat, id string) (found bool, kind, state string, d *mediaDetails, err error) {
	err = s.db.QueryRowContext(ctx, "SELECT kind,state FROM messages WHERE chat_id=? AND id=?", chat, id).Scan(&kind, &state)
	if errors.Is(err, sql.ErrNoRows) {
		return false, "", "", nil, nil
	}
	if err != nil {
		return false, "", "", nil, err
	}
	row := &mediaDetails{}
	err = s.db.QueryRowContext(ctx, `SELECT kind,mime_type,file_length,file_name,voice,seconds,media_type,direct_path,media_key,
 file_enc_sha256,file_sha256 FROM media WHERE chat_id=? AND message_id=?`, chat, id).Scan(&row.Kind, &row.MimeType, &row.FileLength,
		&row.FileName, &row.Voice, &row.Seconds, &row.MediaType, &row.DirectPath, &row.MediaKey, &row.FileEncSHA256, &row.FileSHA256)
	if errors.Is(err, sql.ErrNoRows) {
		return true, kind, state, nil, nil
	}
	if err != nil {
		return false, "", "", nil, err
	}
	return true, kind, state, row, nil
}

// mediaDownloader is the part of the WhatsApp client that opens a stored file; tests replace it.
type mediaDownloader interface {
	IsConnected() bool
	IsLoggedIn() bool
	DownloadMediaWithPath(ctx context.Context, directPath string, encFileHash, fileHash, mediaKey []byte,
		mediaType whatsmeow.MediaType, mmsType string, allowNoHash bool) ([]byte, error)
}

// Reasons /media gives for not returning a file. The body is always {"reason": ...}; no answer carries upstream text,
// keys, paths or the chat.
var mediaRefusals = map[string]int{
	"invalid":     http.StatusBadRequest,
	"not_found":   http.StatusNotFound,
	"hidden":      http.StatusForbidden,
	"no_media":    http.StatusUnprocessableEntity,
	"no_details":  http.StatusUnprocessableEntity,
	"too_large":   http.StatusRequestEntityTooLarge,
	"gone":        http.StatusGone,
	"unavailable": http.StatusServiceUnavailable,
}

func refuseMedia(w http.ResponseWriter, reason string) {
	w.Header().Set("Content-Type", "application/json")
	// A HEAD answer has no body, so the reason is also a header.
	w.Header().Set("X-WhatsApp-Reason", reason)
	w.WriteHeader(mediaRefusals[reason])
	json.NewEncoder(w).Encode(map[string]string{"reason": reason})
}

// mediaTarget makes every check that needs only the index: the message exists, is an ordinary and active media message,
// has stored details and is not over the limit. A chat the owner hid or made send-only answers exactly like an unknown
// chat. It returns the details, or the reason the file cannot be opened.
func (r *receiver) mediaTarget(ctx context.Context, chat, id string) (*mediaDetails, string) {
	if r.mode(ctx, chat) != modeVisible {
		return nil, "not_found"
	}
	found, kind, state, d, err := r.index.mediaOf(ctx, chat, id)
	switch {
	case err != nil:
		return nil, "unavailable"
	case !found:
		return nil, "not_found"
	case state == "omitted" || kind == "ephemeral_or_view_once":
		return nil, "hidden"
	}
	mediaType, isMedia := mediaKinds[kind]
	switch {
	case state != "active" || !isMedia:
		return nil, "no_media"
	case d == nil || d.Kind != kind || d.MediaType != string(mediaType):
		return nil, "no_details"
	case d.FileLength > maxMediaBytes:
		return nil, "too_large"
	}
	return d, ""
}

// setMediaHeaders describes the file: its type, its kind and, when there is one, its file name and voice-note flag.
func setMediaHeaders(h http.Header, d *mediaDetails) {
	if d.MimeType != "" {
		h.Set("Content-Type", d.MimeType)
	} else {
		h.Set("Content-Type", "application/octet-stream")
	}
	h.Set("X-WhatsApp-Kind", d.Kind)
	if d.FileName != "" {
		h.Set("X-WhatsApp-File-Name", url.PathEscape(d.FileName))
	}
	if d.Voice {
		h.Set("X-WhatsApp-Voice", "1")
	}
}

// serveMedia answers /media?chat_id=&id= on the read socket. GET returns the decrypted file of one message. HEAD makes
// the same index checks and describes the file, with Content-Length the indexed file length when it is known, without
// contacting WhatsApp or downloading: the host asks first, so it can reuse a file it already saved.
func (r *receiver) serveMedia(w http.ResponseWriter, req *http.Request) {
	// A download can outlast the server's ordinary write limit.
	_ = http.NewResponseController(w).SetWriteDeadline(time.Now().Add(mediaTimeout + 20*time.Second))
	q := req.URL.Query()
	for key, values := range q {
		if (key != "chat_id" && key != "id") || len(values) != 1 {
			refuseMedia(w, "invalid")
			return
		}
	}
	chat, id := q.Get("chat_id"), q.Get("id")
	if chat == "" || id == "" || len(chat) > 256 || len(id) > 256 {
		refuseMedia(w, "invalid")
		return
	}
	ctx, cancel := context.WithTimeout(req.Context(), mediaTimeout)
	defer cancel()
	d, reason := r.mediaTarget(ctx, chat, id)
	if reason != "" {
		refuseMedia(w, reason)
		return
	}
	if req.Method == http.MethodHead {
		setMediaHeaders(w.Header(), d)
		if d.FileLength > 0 {
			w.Header().Set("Content-Length", strconv.FormatInt(d.FileLength, 10))
		}
		w.WriteHeader(http.StatusOK)
		return
	}
	if r.media == nil || !r.media.IsConnected() || !r.media.IsLoggedIn() || !r.mediaMu.TryLock() {
		refuseMedia(w, "unavailable")
		return
	}
	defer r.mediaMu.Unlock()
	data, err := r.media.DownloadMediaWithPath(ctx, d.DirectPath, d.FileEncSHA256, d.FileSHA256, d.MediaKey, whatsmeow.MediaType(d.MediaType), "", false)
	switch {
	case errors.Is(err, errMediaTooLarge):
		refuseMedia(w, "too_large")
		return
	case errors.Is(err, whatsmeow.ErrMediaDownloadFailedWith403) || errors.Is(err, whatsmeow.ErrMediaDownloadFailedWith404) ||
		errors.Is(err, whatsmeow.ErrMediaDownloadFailedWith410):
		refuseMedia(w, "gone")
		return
	case err != nil:
		refuseMedia(w, "unavailable")
		return
	case len(data) > maxMediaBytes:
		refuseMedia(w, "too_large")
		return
	}
	setMediaHeaders(w.Header(), d)
	w.Header().Set("Content-Length", strconv.Itoa(len(data)))
	w.WriteHeader(http.StatusOK)
	w.Write(data)
}

var errMediaTooLarge = errors.New("media is larger than the download limit")

// cappedTransport stops a media download that is larger than the limit, however large the sender claimed the file to
// be: the whatsmeow download reads a whole answer into memory.
type cappedTransport struct {
	base  http.RoundTripper
	limit int64
}

func (t cappedTransport) RoundTrip(req *http.Request) (*http.Response, error) {
	res, err := t.base.RoundTrip(req)
	if err != nil {
		return nil, err
	}
	if res.ContentLength > t.limit {
		res.Body.Close()
		return nil, errMediaTooLarge
	}
	res.Body = &cappedBody{ReadCloser: res.Body, left: t.limit}
	return res, nil
}

type cappedBody struct {
	io.ReadCloser
	left int64
}

func (b *cappedBody) Read(p []byte) (int, error) {
	n, err := b.ReadCloser.Read(p)
	b.left -= int64(n)
	if b.left < 0 {
		return n, errMediaTooLarge
	}
	return n, err
}

func cappedMediaClient() *http.Client {
	return &http.Client{Transport: cappedTransport{base: http.DefaultTransport.(*http.Transport).Clone(), limit: maxEncryptedMediaBytes}}
}
