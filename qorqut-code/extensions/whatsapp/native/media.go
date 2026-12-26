package main

import (
	"bytes"
	"cmp"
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

const (
	maxMediaBytes = 25 << 20
	mediaTimeout  = 60 * time.Second
)

var mediaKinds = map[string]whatsmeow.MediaType{
	"image":    whatsmeow.MediaImage,
	"audio":    whatsmeow.MediaAudio,
	"video":    whatsmeow.MediaVideo,
	"document": whatsmeow.MediaDocument,
}

// mediaDetails locates and decrypts one message's file; no answer or log may carry its path, key or hashes.
type mediaDetails struct {
	Kind, MimeType                      string
	FileLength                          int64
	FileName                            string
	Voice                               bool
	Seconds                             int64
	MediaType, DirectPath               string
	MediaKey, FileEncSHA256, FileSHA256 []byte
}

// fields matches mediaColumns.
func (d *mediaDetails) fields() []any {
	return []any{&d.Kind, &d.MimeType, &d.FileLength, &d.FileName, &d.Voice, &d.Seconds, &d.MediaType, &d.DirectPath,
		&d.MediaKey, &d.FileEncSHA256, &d.FileSHA256}
}

const mediaColumns = "kind,mime_type,file_length,file_name,voice,seconds,media_type,direct_path,media_key,file_enc_sha256,file_sha256"

var mimePattern = regexp.MustCompile(`(?i)^[a-z0-9][a-z0-9!#$&^_.+-]*/[a-z0-9][a-z0-9!#$&^_.+-]*(; ?[a-z0-9_-]+=[a-z0-9._+-]+)*$`)

func cleanMimeType(value string) string {
	if len(value) > 100 || !mimePattern.MatchString(value) {
		return ""
	}
	return value
}

func isControlRune(r rune) bool { return r < 0x20 || r == 0x7f }

func cleanFileName(value string) string {
	if !utf8.ValidString(value) {
		return ""
	}
	value = strings.Map(func(r rune) rune {
		if isControlRune(r) {
			return -1
		}
		return r
	}, value)
	end := len(value)
	if end > 255 {
		for end = 255; !utf8.RuneStart(value[end]); end-- {
		}
	}
	return value[:end]
}

func newMediaDetails(kind string, file whatsmeow.DownloadableMessage, mime string, length uint64, name string, voice bool, seconds uint32) *mediaDetails {
	mediaType, ok := mediaKinds[kind]
	if !ok || file.GetDirectPath() == "" || len(file.GetMediaKey()) == 0 || len(file.GetFileEncSHA256()) == 0 || len(file.GetFileSHA256()) == 0 {
		return nil
	}
	return &mediaDetails{Kind: kind, MimeType: cleanMimeType(mime), FileLength: int64(min(length, math.MaxInt64)),
		FileName: cleanFileName(name), Voice: voice, Seconds: int64(seconds), MediaType: string(mediaType),
		DirectPath: file.GetDirectPath(), MediaKey: bytes.Clone(file.GetMediaKey()),
		FileEncSHA256: bytes.Clone(file.GetFileEncSHA256()), FileSHA256: bytes.Clone(file.GetFileSHA256())}
}

// putMedia runs in put's transaction. Only an active message keeps a row; an edit without details leaves it.
func putMedia(ctx context.Context, tx *sql.Tx, m message) error {
	var state string
	err := tx.QueryRowContext(ctx, "SELECT state FROM messages WHERE chat_id=? AND id=?", m.ChatID, m.ID).Scan(&state)
	switch {
	case err != nil:
	case state != "active":
		_, err = tx.ExecContext(ctx, "DELETE FROM media WHERE chat_id=? AND message_id=?", m.ChatID, m.ID)
	case m.media != nil:
		_, err = tx.ExecContext(ctx, "INSERT INTO media(chat_id,message_id,"+mediaColumns+`) VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?)
 ON CONFLICT(chat_id,message_id) DO UPDATE SET kind=excluded.kind,mime_type=excluded.mime_type,file_length=excluded.file_length,
 file_name=excluded.file_name,voice=excluded.voice,seconds=excluded.seconds,media_type=excluded.media_type,
 direct_path=excluded.direct_path,media_key=excluded.media_key,file_enc_sha256=excluded.file_enc_sha256,file_sha256=excluded.file_sha256`,
			append([]any{m.ChatID, m.ID}, m.media.fields()...)...)
	}
	return err
}

func (s *index) mediaOf(ctx context.Context, chat string, id string) (found bool, kind string, state string, d *mediaDetails, err error) {
	err = s.db.QueryRowContext(ctx, "SELECT kind,state FROM messages WHERE chat_id=? AND id=?", chat, id).Scan(&kind, &state)
	if errors.Is(err, sql.ErrNoRows) {
		return false, "", "", nil, nil
	}
	if err == nil {
		d = &mediaDetails{}
		err = s.db.QueryRowContext(ctx, "SELECT "+mediaColumns+" FROM media WHERE chat_id=? AND message_id=?", chat, id).Scan(d.fields()...)
		if errors.Is(err, sql.ErrNoRows) {
			d, err = nil, nil
		}
	}
	if err != nil {
		return false, "", "", nil, err
	}
	return true, kind, state, d, nil
}

type mediaDownloader interface {
	IsConnected() bool
	IsLoggedIn() bool
	DownloadMediaWithPath(ctx context.Context, directPath string, encFileHash, fileHash, mediaKey []byte,
		mediaType whatsmeow.MediaType, mmsType string, allowNoHash bool) ([]byte, error)
}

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
	w.Header().Set("X-WhatsApp-Reason", reason) // a HEAD answer has no body
	w.WriteHeader(mediaRefusals[reason])
	json.NewEncoder(w).Encode(map[string]string{"reason": reason})
}

func (r *receiver) mediaTarget(ctx context.Context, chat, id string) (*mediaDetails, string) {
	// Hidden and send-only chats answer like unknown ones.
	if r.mode(ctx, chat) != modeVisible {
		return nil, "not_found"
	}
	found, kind, state, d, err := r.index.mediaOf(ctx, chat, id)
	mediaType, isMedia := mediaKinds[kind]
	switch {
	case err != nil:
		return nil, "unavailable"
	case !found:
		return nil, "not_found"
	case state == "omitted" || kind == "ephemeral_or_view_once":
		return nil, "hidden"
	case state != "active" || !isMedia:
		return nil, "no_media"
	case d == nil || d.Kind != kind || d.MediaType != string(mediaType):
		return nil, "no_details"
	case d.FileLength > maxMediaBytes:
		return nil, "too_large"
	}
	return d, ""
}

func setMediaHeaders(h http.Header, d *mediaDetails) {
	h.Set("Content-Type", cmp.Or(d.MimeType, "application/octet-stream"))
	h.Set("X-WhatsApp-Kind", d.Kind)
	if d.FileName != "" {
		h.Set("X-WhatsApp-File-Name", url.PathEscape(d.FileName))
	}
	if d.Voice {
		h.Set("X-WhatsApp-Voice", "1")
	}
}

func (r *receiver) download(ctx context.Context, d *mediaDetails) ([]byte, string) {
	data, err := r.media.DownloadMediaWithPath(ctx, d.DirectPath, d.FileEncSHA256, d.FileSHA256, d.MediaKey, whatsmeow.MediaType(d.MediaType), "", false)
	switch {
	case errors.Is(err, errMediaTooLarge), err == nil && len(data) > maxMediaBytes:
		return nil, "too_large"
	case errors.Is(err, whatsmeow.ErrMediaDownloadFailedWith403), errors.Is(err, whatsmeow.ErrMediaDownloadFailedWith404),
		errors.Is(err, whatsmeow.ErrMediaDownloadFailedWith410):
		return nil, "gone"
	case err != nil:
		return nil, "unavailable"
	}
	return data, ""
}

func (r *receiver) serveMedia(w http.ResponseWriter, req *http.Request) {
	// A download may outlast the server's write limit.
	_ = http.NewResponseController(w).SetWriteDeadline(time.Now().Add(mediaTimeout + 20*time.Second))
	q := req.URL.Query()
	for key, values := range q {
		if key != "chat_id" && key != "id" || len(values) != 1 {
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
	head := req.Method == http.MethodHead
	var data []byte
	if reason == "" && !head {
		if !isOnline(r.media) || !r.mediaMu.TryLock() {
			reason = "unavailable"
		} else {
			defer r.mediaMu.Unlock() // held until the file is written out
			data, reason = r.download(ctx, d)
		}
	}
	if reason != "" {
		refuseMedia(w, reason)
		return
	}
	setMediaHeaders(w.Header(), d)
	length := int64(len(data))
	if head {
		length = d.FileLength
	}
	if !head || length > 0 {
		w.Header().Set("Content-Length", strconv.FormatInt(length, 10))
	}
	w.WriteHeader(http.StatusOK)
	w.Write(data)
}

var errMediaTooLarge = errors.New("media is larger than the download limit")

// cappedTransport bounds downloads: whatsmeow reads a whole answer into memory, whatever size was claimed.
type cappedTransport struct {
	base  http.RoundTripper
	limit int64
}

func (t cappedTransport) RoundTrip(req *http.Request) (*http.Response, error) {
	res, err := t.base.RoundTrip(req)
	switch {
	case err != nil:
		return nil, err
	case res.ContentLength > t.limit:
		res.Body.Close()
		return nil, errMediaTooLarge
	}
	res.Body = &cappedBody{res.Body, t.limit}
	return res, nil
}

type cappedBody struct {
	io.ReadCloser
	left int64
}

func (b *cappedBody) Read(p []byte) (int, error) {
	n, err := b.ReadCloser.Read(p)
	if b.left -= int64(n); b.left < 0 {
		err = errMediaTooLarge
	}
	return n, err
}

func cappedMediaClient() *http.Client {
	// Encryption adds up to 16 bytes of padding and a 10 byte check value.
	return &http.Client{Transport: cappedTransport{base: http.DefaultTransport.(*http.Transport).Clone(), limit: maxMediaBytes + 64}}
}
