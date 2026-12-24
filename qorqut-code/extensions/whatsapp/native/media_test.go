package main

import (
	"bytes"
	"context"
	"encoding/json"
	"errors"
	"fmt"
	"io"
	"net/http"
	"net/http/httptest"
	"net/url"
	"path/filepath"
	"strings"
	"sync"
	"testing"
	"time"

	"go.mau.fi/whatsmeow"
	"go.mau.fi/whatsmeow/proto/waCommon"
	"go.mau.fi/whatsmeow/proto/waE2E"
	"go.mau.fi/whatsmeow/types"
	"go.mau.fi/whatsmeow/types/events"
	"google.golang.org/protobuf/proto"
)

var (
	testKey    = bytes.Repeat([]byte{0x11}, 32)
	testEncSum = bytes.Repeat([]byte{0x22}, 32)
	testSum    = bytes.Repeat([]byte{0x33}, 32)
)

func mediaEvent(id string, content *waE2E.Message) *events.Message {
	chat, _ := types.ParseJID(chatWithMessage)
	return &events.Message{
		Info:    types.MessageInfo{MessageSource: types.MessageSource{Chat: chat, Sender: chat}, ID: id, Timestamp: time.Unix(100, 0)},
		Message: content,
	}
}

func imageContent(caption string) *waE2E.ImageMessage {
	return &waE2E.ImageMessage{Caption: proto.String(caption), Mimetype: proto.String("image/jpeg"), FileLength: proto.Uint64(1234),
		DirectPath: proto.String("/v/t62/image-path"), MediaKey: testKey, FileEncSHA256: testEncSum, FileSHA256: testSum}
}

func extractOne(t *testing.T, id string, content *waE2E.Message) message {
	t.Helper()
	m, ok := extract(mediaEvent(id, content), "live", false)
	if !ok {
		t.Fatalf("extract refused message %s", id)
	}
	return m
}

func TestExtractKeepsMediaDetails(t *testing.T) {
	m := extractOne(t, "IMG", &waE2E.Message{ImageMessage: imageContent("a cat")})
	if m.Kind != "image" || m.Text != "a cat" || m.media == nil {
		t.Fatalf("image: %+v", m)
	}
	d := m.media
	if d.Kind != "image" || d.MimeType != "image/jpeg" || d.FileLength != 1234 || d.DirectPath != "/v/t62/image-path" ||
		d.MediaType != string(whatsmeow.MediaImage) || !bytes.Equal(d.MediaKey, testKey) || !bytes.Equal(d.FileEncSHA256, testEncSum) || !bytes.Equal(d.FileSHA256, testSum) {
		t.Errorf("image details: %+v", d)
	}

	m = extractOne(t, "PTT", &waE2E.Message{AudioMessage: &waE2E.AudioMessage{Mimetype: proto.String("audio/ogg; codecs=opus"), PTT: proto.Bool(true),
		Seconds: proto.Uint32(7), FileLength: proto.Uint64(900), DirectPath: proto.String("/v/t62/audio"), MediaKey: testKey, FileEncSHA256: testEncSum, FileSHA256: testSum}})
	if m.Kind != "audio" || m.media == nil || !m.media.Voice || m.media.Seconds != 7 || m.media.MimeType != "audio/ogg; codecs=opus" || m.media.MediaType != string(whatsmeow.MediaAudio) {
		t.Errorf("voice note: %+v / %+v", m, m.media)
	}

	m = extractOne(t, "VID", &waE2E.Message{VideoMessage: &waE2E.VideoMessage{Caption: proto.String("clip"), Mimetype: proto.String("video/mp4"), Seconds: proto.Uint32(12),
		FileLength: proto.Uint64(5000), DirectPath: proto.String("/v/t62/video"), MediaKey: testKey, FileEncSHA256: testEncSum, FileSHA256: testSum}})
	if m.Kind != "video" || m.Text != "clip" || m.media == nil || m.media.Seconds != 12 || m.media.Voice || m.media.MediaType != string(whatsmeow.MediaVideo) {
		t.Errorf("video: %+v / %+v", m, m.media)
	}

	m = extractOne(t, "DOC", &waE2E.Message{DocumentMessage: &waE2E.DocumentMessage{FileName: proto.String("report\x00.pdf"), Mimetype: proto.String("application/pdf"),
		FileLength: proto.Uint64(777), DirectPath: proto.String("/v/t62/doc"), MediaKey: testKey, FileEncSHA256: testEncSum, FileSHA256: testSum}})
	if m.Kind != "document" || m.media == nil || m.media.FileName != "report.pdf" || m.media.MediaType != string(whatsmeow.MediaDocument) {
		t.Errorf("document: %+v / %+v", m, m.media)
	}
}

func TestExtractKeepsNothingForHiddenOrOtherKinds(t *testing.T) {
	once := imageContent("secret")
	once.ViewOnce = proto.Bool(true)
	for name, content := range map[string]*waE2E.Message{
		"view once flag": {ImageMessage: once},
		"view once nest": {ViewOnceMessage: &waE2E.FutureProofMessage{Message: &waE2E.Message{ImageMessage: imageContent("x")}}},
		"ephemeral wrap": {EphemeralMessage: &waE2E.FutureProofMessage{Message: &waE2E.Message{ImageMessage: imageContent("x")}}},
		"ephemeral level": {ImageMessage: func() *waE2E.ImageMessage {
			i := imageContent("x")
			i.ContextInfo = &waE2E.ContextInfo{Expiration: proto.Uint32(86400)}
			return i
		}()},
	} {
		m := extractOne(t, "H", content)
		if m.Kind != "ephemeral_or_view_once" || m.State != "omitted" || m.media != nil {
			t.Errorf("%s: kind=%s state=%s media=%v", name, m.Kind, m.State, m.media)
		}
	}
	if m, ok := extract(mediaEvent("CHAT", &waE2E.Message{ImageMessage: imageContent("x")}), "history", true); !ok || m.media != nil || m.State != "omitted" {
		t.Errorf("a disappearing chat's history must keep no media: %+v", m)
	}
	m := extractOne(t, "STK", &waE2E.Message{StickerMessage: &waE2E.StickerMessage{DirectPath: proto.String("/v/sticker"), MediaKey: testKey, FileEncSHA256: testEncSum, FileSHA256: testSum}})
	if m.Kind != "sticker" || m.media != nil {
		t.Errorf("sticker: %+v", m)
	}
	m = extractOne(t, "TXT", &waE2E.Message{Conversation: proto.String("hello")})
	if m.media != nil {
		t.Errorf("text: %+v", m)
	}
	// A media message without its full download details is indexed, but cannot be opened later.
	partial := imageContent("x")
	partial.MediaKey = nil
	if m = extractOne(t, "PART", &waE2E.Message{ImageMessage: partial}); m.Kind != "image" || m.media != nil {
		t.Errorf("partial details: %+v", m)
	}
}

func TestMediaDetailsAreCleaned(t *testing.T) {
	long := strings.Repeat("é", 200)
	img := imageContent("x")
	img.Mimetype = proto.String("image/jpeg\r\nX-Injected: 1")
	d := newMediaDetails("document", img, img.GetMimetype(), 1, long+"\n", false, 0)
	if d == nil || d.MimeType != "" || len(d.FileName) > 255 || strings.ContainsAny(d.FileName, "\n") || !strings.HasPrefix(d.FileName, "é") {
		t.Errorf("details: %+v", d)
	}
	if got := cleanMimeType("audio/ogg; codecs=opus"); got != "audio/ogg; codecs=opus" {
		t.Errorf("mime = %q", got)
	}
	if d := newMediaDetails("sticker", img, "image/webp", 1, "", false, 0); d != nil {
		t.Errorf("sticker kind must have no details: %+v", d)
	}
}

func putMediaMessage(t *testing.T, idx *index, id string, content *waE2E.Message) {
	t.Helper()
	if err := idx.put(context.Background(), extractOne(t, id, content)); err != nil {
		t.Fatal(err)
	}
}

func mediaRows(t *testing.T, idx *index) int {
	t.Helper()
	var n int
	if err := idx.db.QueryRow("SELECT COUNT(*) FROM media").Scan(&n); err != nil {
		t.Fatal(err)
	}
	return n
}

func TestMediaRoundTripEditAndRevoke(t *testing.T) {
	idx := testIndex(t)
	ctx := context.Background()
	putMediaMessage(t, idx, "IMG", &waE2E.Message{ImageMessage: imageContent("first")})
	found, kind, state, d, err := idx.mediaOf(ctx, chatWithMessage, "IMG")
	if err != nil || !found || kind != "image" || state != "active" || d == nil || d.DirectPath != "/v/t62/image-path" || !bytes.Equal(d.MediaKey, testKey) ||
		!bytes.Equal(d.FileEncSHA256, testEncSum) || !bytes.Equal(d.FileSHA256, testSum) || d.FileLength != 1234 || d.MimeType != "image/jpeg" {
		t.Fatalf("round trip: %v %v %v %v %+v", found, kind, state, err, d)
	}
	// An edit that carries no media details keeps the stored ones.
	edit := mediaEvent("EDIT", &waE2E.Message{ProtocolMessage: &waE2E.ProtocolMessage{Type: waE2E.ProtocolMessage_MESSAGE_EDIT.Enum(),
		Key: &waCommon.MessageKey{ID: proto.String("IMG")}, TimestampMS: proto.Int64(200000),
		EditedMessage: &waE2E.Message{ImageMessage: &waE2E.ImageMessage{Caption: proto.String("second")}}}})
	m, ok := extract(edit, "live", false)
	if !ok || m.ID != "IMG" || m.Text != "second" || m.media != nil {
		t.Fatalf("edit extract: %+v %v", m, ok)
	}
	if err = idx.put(ctx, m); err != nil {
		t.Fatal(err)
	}
	if _, _, _, d, _ = idx.mediaOf(ctx, chatWithMessage, "IMG"); d == nil || mediaRows(t, idx) != 1 {
		t.Fatalf("an edit must not remove the media row: %+v rows=%d", d, mediaRows(t, idx))
	}
	// A revocation removes the row and keeps only the tombstone.
	revoke := mediaEvent("REV", &waE2E.Message{ProtocolMessage: &waE2E.ProtocolMessage{Type: waE2E.ProtocolMessage_REVOKE.Enum(), Key: &waCommon.MessageKey{ID: proto.String("IMG")}}})
	m, ok = extract(revoke, "live", false)
	if !ok || m.State != "deleted" {
		t.Fatalf("revoke extract: %+v %v", m, ok)
	}
	if err = idx.put(ctx, m); err != nil {
		t.Fatal(err)
	}
	found, _, state, d, _ = idx.mediaOf(ctx, chatWithMessage, "IMG")
	if !found || state != "deleted" || d != nil || mediaRows(t, idx) != 0 {
		t.Errorf("after revoke: found=%v state=%s details=%v rows=%d", found, state, d, mediaRows(t, idx))
	}
	// Delayed history cannot bring the details back.
	putMediaMessage(t, idx, "IMG", &waE2E.Message{ImageMessage: imageContent("late")})
	if mediaRows(t, idx) != 0 {
		t.Error("a deleted message regained its media row")
	}
}

func TestMediaRowFollowsHiddenState(t *testing.T) {
	idx := testIndex(t)
	putMediaMessage(t, idx, "IMG", &waE2E.Message{ImageMessage: imageContent("x")})
	hidden, _ := extract(mediaEvent("IMG", &waE2E.Message{ImageMessage: imageContent("x")}), "history", true)
	if err := idx.put(context.Background(), hidden); err != nil {
		t.Fatal(err)
	}
	if _, _, state, d, _ := idx.mediaOf(context.Background(), chatWithMessage, "IMG"); state != "omitted" || d != nil || mediaRows(t, idx) != 0 {
		t.Errorf("a message later seen as disappearing keeps no details: state=%s details=%v", state, d)
	}
	putMediaMessage(t, idx, "IMG", &waE2E.Message{ImageMessage: imageContent("x")})
	if mediaRows(t, idx) != 0 {
		t.Error("an omitted message regained its media row")
	}
}

func TestExistingIndexGainsMediaTable(t *testing.T) {
	path := filepath.Join(t.TempDir(), "messages.sqlite3")
	idx, err := openIndex(path)
	if err != nil {
		t.Fatal(err)
	}
	if _, err = idx.db.Exec("DROP TABLE media"); err != nil {
		t.Fatal(err)
	}
	if err = idx.put(context.Background(), message{ChatID: chatWithMessage, ID: "OLD", Kind: "image", State: "active", Source: "history", SentAt: 1, version: 1}); err != nil {
		t.Fatal(err)
	}
	idx.db.Close()
	idx, err = openIndex(path)
	if err != nil {
		t.Fatalf("an index made before the media table must open: %v", err)
	}
	defer idx.db.Close()
	found, kind, _, d, err := idx.mediaOf(context.Background(), chatWithMessage, "OLD")
	if err != nil || !found || kind != "image" || d != nil {
		t.Errorf("older message: %v %v %v %v", found, kind, d, err)
	}
}

func TestReadActionsNeverReturnMediaDetails(t *testing.T) {
	idx := testIndex(t)
	putMediaMessage(t, idx, "IMG", &waE2E.Message{ImageMessage: imageContent("a cat")})
	h := readHandler(&receiver{index: idx})
	for _, path := range []string{"/messages?chat_id=" + url.QueryEscape(chatWithMessage), "/changes", "/chats", "/status"} {
		rec := httptest.NewRecorder()
		h.ServeHTTP(rec, httptest.NewRequest(http.MethodGet, path, nil))
		body := rec.Body.String()
		for _, secret := range []string{"image-path", "direct", "media_key", "mediaKey", "MediaKey", string(testKey), "FileEncSHA256", "file_enc"} {
			if strings.Contains(body, secret) {
				t.Errorf("%s leaks %q: %s", path, secret, body)
			}
		}
		if strings.Contains(path, "messages") && !strings.Contains(body, `"kind":"image"`) {
			t.Errorf("the image message must still be listed: %s", body)
		}
	}
	rec := httptest.NewRecorder()
	h.ServeHTTP(rec, httptest.NewRequest(http.MethodGet, "/status", nil))
	var status map[string]any
	if err := json.Unmarshal(rec.Body.Bytes(), &status); err != nil {
		t.Fatal(err)
	}
	if coverage, _ := status["coverage"].(string); strings.Contains(coverage, "not downloaded") || !strings.Contains(coverage, "whatsapp_media") {
		t.Errorf("coverage note: %q", coverage)
	}
}

type fakeDownloader struct {
	connected bool
	data      []byte
	err       error
	calls     int
	got       struct {
		path              string
		enc, sum, key     []byte
		mediaType, mms    string
		allowNoHash       bool
		contextHasTimeout bool
	}
}

func (f *fakeDownloader) IsConnected() bool { return f.connected }
func (f *fakeDownloader) IsLoggedIn() bool  { return f.connected }
func (f *fakeDownloader) DownloadMediaWithPath(ctx context.Context, directPath string, enc, sum, key []byte, mediaType whatsmeow.MediaType, mms string, allowNoHash bool) ([]byte, error) {
	f.calls++
	f.got.path, f.got.enc, f.got.sum, f.got.key = directPath, enc, sum, key
	f.got.mediaType, f.got.mms, f.got.allowNoHash = string(mediaType), mms, allowNoHash
	_, f.got.contextHasTimeout = ctx.Deadline()
	return f.data, f.err
}

func askMedia(t *testing.T, r *receiver, chat, id string) *httptest.ResponseRecorder {
	t.Helper()
	rec := httptest.NewRecorder()
	query := url.Values{"chat_id": {chat}, "id": {id}}.Encode()
	readHandler(r).ServeHTTP(rec, httptest.NewRequest(http.MethodGet, "/media?"+query, nil))
	return rec
}

func reasonOf(t *testing.T, rec *httptest.ResponseRecorder) string {
	t.Helper()
	var out map[string]string
	if err := json.Unmarshal(rec.Body.Bytes(), &out); err != nil || len(out) != 1 {
		t.Fatalf("refusal body %q: %v", rec.Body.String(), err)
	}
	return out["reason"]
}

func TestMediaRouteReasons(t *testing.T) {
	idx := testIndex(t)
	ctx := context.Background()
	putMediaMessage(t, idx, "IMG", &waE2E.Message{ImageMessage: imageContent("a cat")})
	putMediaMessage(t, idx, "STK", &waE2E.Message{StickerMessage: &waE2E.StickerMessage{DirectPath: proto.String("/v/s"), MediaKey: testKey, FileEncSHA256: testEncSum, FileSHA256: testSum}})
	putMediaMessage(t, idx, "REACT", &waE2E.Message{ReactionMessage: &waE2E.ReactionMessage{Text: proto.String("+")}})
	once := imageContent("secret")
	once.ViewOnce = proto.Bool(true)
	putMediaMessage(t, idx, "ONCE", &waE2E.Message{ImageMessage: once})
	partial := imageContent("x")
	partial.DirectPath = nil
	putMediaMessage(t, idx, "OLD", &waE2E.Message{ImageMessage: partial})
	big := imageContent("big")
	big.FileLength = proto.Uint64(maxMediaBytes + 1)
	putMediaMessage(t, idx, "BIG", &waE2E.Message{ImageMessage: big})
	exact := imageContent("edge")
	exact.FileLength = proto.Uint64(maxMediaBytes)
	putMediaMessage(t, idx, "EXACT", &waE2E.Message{ImageMessage: exact})
	putMediaMessage(t, idx, "GONE", &waE2E.Message{ImageMessage: imageContent("gone")})
	putMediaMessage(t, idx, "DEL", &waE2E.Message{ImageMessage: imageContent("deleted")})
	if err := idx.put(ctx, message{ChatID: chatWithMessage, ID: "DEL", Kind: "deleted", State: "deleted", Source: "live", version: 9}); err != nil {
		t.Fatal(err)
	}
	// An old message of the first index format, with no media row at all.
	putMediaMessage(t, idx, "NODETAIL", &waE2E.Message{ImageMessage: imageContent("older")})
	if _, err := idx.db.Exec("DELETE FROM media WHERE message_id='NODETAIL'"); err != nil {
		t.Fatal(err)
	}

	dl := &fakeDownloader{connected: true, data: []byte("PIXELS")}
	r := &receiver{index: idx, media: dl}
	cases := []struct {
		id     string
		status int
		reason string
		calls  int
	}{
		{"MISSING", http.StatusNotFound, "not_found", 0},
		{"ONCE", http.StatusForbidden, "hidden", 0},
		{"M1", http.StatusUnprocessableEntity, "no_media", 0},
		{"STK", http.StatusUnprocessableEntity, "no_media", 0},
		{"REACT", http.StatusUnprocessableEntity, "no_media", 0},
		{"DEL", http.StatusUnprocessableEntity, "no_media", 0},
		{"OLD", http.StatusUnprocessableEntity, "no_details", 0},
		{"NODETAIL", http.StatusUnprocessableEntity, "no_details", 0},
		{"BIG", http.StatusRequestEntityTooLarge, "too_large", 0},
	}
	for _, c := range cases {
		rec := askMedia(t, r, chatWithMessage, c.id)
		if rec.Code != c.status || reasonOf(t, rec) != c.reason || dl.calls != c.calls {
			t.Errorf("%s: status %d reason %q calls %d; want %d %q %d (%s)", c.id, rec.Code, rec.Body.String(), dl.calls, c.status, c.reason, c.calls, rec.Body.String())
		}
	}
	if rec := askMedia(t, r, chatNoMessages, "IMG"); rec.Code != http.StatusNotFound {
		t.Errorf("the same id in another chat: %d", rec.Code)
	}

	// A file of exactly the limit is opened.
	if rec := askMedia(t, r, chatWithMessage, "EXACT"); rec.Code != http.StatusOK || dl.calls != 1 {
		t.Errorf("limit-size file: %d calls=%d", rec.Code, dl.calls)
	}
	dl.calls = 0

	// Download failures.
	for name, c := range map[string]struct {
		err    error
		data   []byte
		status int
		reason string
	}{
		"expired 410":    {fmt.Errorf("failed to download media from last host: %w", whatsmeow.ErrMediaDownloadFailedWith410), nil, http.StatusGone, "gone"},
		"not found 404":  {whatsmeow.ErrMediaDownloadFailedWith404, nil, http.StatusGone, "gone"},
		"forbidden 403":  {whatsmeow.ErrMediaDownloadFailedWith403, nil, http.StatusGone, "gone"},
		"other":          {errors.New("secret upstream text /v/t62/image-path"), nil, http.StatusServiceUnavailable, "unavailable"},
		"cap hit":        {fmt.Errorf("wrapped: %w", errMediaTooLarge), nil, http.StatusRequestEntityTooLarge, "too_large"},
		"claimed length": {nil, make([]byte, maxMediaBytes+1), http.StatusRequestEntityTooLarge, "too_large"},
	} {
		dl.err, dl.data = c.err, c.data
		rec := askMedia(t, r, chatWithMessage, "GONE")
		if rec.Code != c.status || reasonOf(t, rec) != c.reason {
			t.Errorf("%s: %d %s", name, rec.Code, rec.Body.String())
		}
		if strings.Contains(rec.Body.String(), "secret") || strings.Contains(rec.Body.String(), "image-path") {
			t.Errorf("%s: answer carries upstream text: %s", name, rec.Body.String())
		}
	}

	// Not connected, or no downloader at all.
	dl.err, dl.connected, dl.calls = nil, false, 0
	if rec := askMedia(t, r, chatWithMessage, "IMG"); rec.Code != http.StatusServiceUnavailable || reasonOf(t, rec) != "unavailable" || dl.calls != 0 {
		t.Errorf("not connected: %d %s calls=%d", rec.Code, rec.Body.String(), dl.calls)
	}
	if rec := askMedia(t, &receiver{index: idx}, chatWithMessage, "IMG"); rec.Code != http.StatusServiceUnavailable {
		t.Errorf("no downloader: %d", rec.Code)
	}
}

func TestMediaRouteReturnsDecryptedFile(t *testing.T) {
	idx := testIndex(t)
	putMediaMessage(t, idx, "IMG", &waE2E.Message{ImageMessage: imageContent("a cat")})
	putMediaMessage(t, idx, "PTT", &waE2E.Message{AudioMessage: &waE2E.AudioMessage{Mimetype: proto.String("audio/ogg; codecs=opus"), PTT: proto.Bool(true),
		DirectPath: proto.String("/v/t62/audio"), MediaKey: testKey, FileEncSHA256: testEncSum, FileSHA256: testSum}})
	putMediaMessage(t, idx, "DOC", &waE2E.Message{DocumentMessage: &waE2E.DocumentMessage{FileName: proto.String("Q3 plan/final?.pdf"), Mimetype: proto.String("application/pdf"),
		DirectPath: proto.String("/v/t62/doc"), MediaKey: testKey, FileEncSHA256: testEncSum, FileSHA256: testSum}})
	dl := &fakeDownloader{connected: true, data: []byte("FILEBYTES")}
	r := &receiver{index: idx, media: dl}

	rec := askMedia(t, r, chatWithMessage, "IMG")
	if rec.Code != http.StatusOK || rec.Body.String() != "FILEBYTES" || rec.Header().Get("Content-Type") != "image/jpeg" ||
		rec.Header().Get("X-WhatsApp-Kind") != "image" || rec.Header().Get("X-WhatsApp-File-Name") != "" || rec.Header().Get("X-WhatsApp-Voice") != "" ||
		rec.Header().Get("Cache-Control") != "no-store" {
		t.Errorf("image: %d %q %v", rec.Code, rec.Body.String(), rec.Header())
	}
	if dl.got.path != "/v/t62/image-path" || !bytes.Equal(dl.got.enc, testEncSum) || !bytes.Equal(dl.got.sum, testSum) || !bytes.Equal(dl.got.key, testKey) ||
		dl.got.mediaType != string(whatsmeow.MediaImage) || dl.got.mms != "" || dl.got.allowNoHash || !dl.got.contextHasTimeout {
		t.Errorf("download arguments: %+v", dl.got)
	}

	rec = askMedia(t, r, chatWithMessage, "PTT")
	if rec.Code != http.StatusOK || rec.Header().Get("Content-Type") != "audio/ogg; codecs=opus" || rec.Header().Get("X-WhatsApp-Kind") != "audio" || rec.Header().Get("X-WhatsApp-Voice") != "1" {
		t.Errorf("voice note: %d %v", rec.Code, rec.Header())
	}

	rec = askMedia(t, r, chatWithMessage, "DOC")
	name, err := url.PathUnescape(rec.Header().Get("X-WhatsApp-File-Name"))
	if rec.Code != http.StatusOK || err != nil || name != "Q3 plan/final?.pdf" || strings.ContainsAny(rec.Header().Get("X-WhatsApp-File-Name"), "/ ?") {
		t.Errorf("document: %d %v %q", rec.Code, rec.Header(), name)
	}
}

func TestMediaRouteInputChecks(t *testing.T) {
	idx := testIndex(t)
	r := &receiver{index: idx, media: &fakeDownloader{connected: true}}
	for name, query := range map[string]string{
		"missing id":   "chat_id=" + chatWithMessage,
		"missing chat": "id=M1",
		"unknown":      "chat_id=" + chatWithMessage + "&id=M1&x=1",
		"repeated":     "chat_id=" + chatWithMessage + "&id=M1&id=M2",
		"too long":     "chat_id=" + chatWithMessage + "&id=" + strings.Repeat("a", 257),
		"empty":        "",
	} {
		rec := httptest.NewRecorder()
		readHandler(r).ServeHTTP(rec, httptest.NewRequest(http.MethodGet, "/media?"+query, nil))
		if rec.Code != http.StatusBadRequest || reasonOf(t, rec) != "invalid" {
			t.Errorf("%s: %d %s", name, rec.Code, rec.Body.String())
		}
	}
	rec := httptest.NewRecorder()
	readHandler(r).ServeHTTP(rec, httptest.NewRequest(http.MethodPost, "/media?chat_id=a&id=b", nil))
	if rec.Code != http.StatusMethodNotAllowed {
		t.Errorf("POST: %d", rec.Code)
	}
}

func TestMediaRouteOpensOneFileAtATime(t *testing.T) {
	idx := testIndex(t)
	putMediaMessage(t, idx, "IMG", &waE2E.Message{ImageMessage: imageContent("a cat")})
	r := &receiver{index: idx, media: &blockingDownloader{started: make(chan struct{}), release: make(chan struct{})}}
	first := make(chan *httptest.ResponseRecorder)
	go func() { first <- askMedia(t, r, chatWithMessage, "IMG") }()
	<-r.media.(*blockingDownloader).started
	if rec := askMedia(t, r, chatWithMessage, "IMG"); rec.Code != http.StatusServiceUnavailable || reasonOf(t, rec) != "unavailable" {
		t.Errorf("second concurrent open: %d %s", rec.Code, rec.Body.String())
	}
	close(r.media.(*blockingDownloader).release)
	if rec := <-first; rec.Code != http.StatusOK {
		t.Errorf("first open: %d %s", rec.Code, rec.Body.String())
	}
}

type blockingDownloader struct {
	once    sync.Once
	started chan struct{}
	release chan struct{}
}

func (b *blockingDownloader) IsConnected() bool { return true }
func (b *blockingDownloader) IsLoggedIn() bool  { return true }
func (b *blockingDownloader) DownloadMediaWithPath(context.Context, string, []byte, []byte, []byte, whatsmeow.MediaType, string, bool) ([]byte, error) {
	b.once.Do(func() { close(b.started) })
	<-b.release
	return []byte("ok"), nil
}

func TestCappedTransportStopsLargeDownloads(t *testing.T) {
	const limit = 100
	serve := func(size int, chunked bool) *httptest.Server {
		return httptest.NewServer(http.HandlerFunc(func(w http.ResponseWriter, _ *http.Request) {
			if chunked {
				for sent := 0; sent < size; sent += 10 {
					w.Write(bytes.Repeat([]byte("x"), 10))
					w.(http.Flusher).Flush()
				}
				return
			}
			w.Header().Set("Content-Length", fmt.Sprint(size))
			w.Write(bytes.Repeat([]byte("x"), size))
		}))
	}
	client := &http.Client{Transport: cappedTransport{base: http.DefaultTransport.(*http.Transport).Clone(), limit: limit}}
	for name, c := range map[string]struct {
		size    int
		chunked bool
		tooBig  bool
	}{
		"within limit":               {limit, false, false},
		"declared length over limit": {limit + 1, false, true},
		"streamed over limit":        {limit + 20, true, true},
		"streamed within limit":      {limit, true, false},
	} {
		server := serve(c.size, c.chunked)
		res, err := client.Get(server.URL)
		var body []byte
		if err == nil {
			body, err = io.ReadAll(res.Body)
			res.Body.Close()
		}
		server.Close()
		if c.tooBig && !errors.Is(err, errMediaTooLarge) {
			t.Errorf("%s: err = %v, %d bytes", name, err, len(body))
		}
		if !c.tooBig && (err != nil || len(body) != c.size) {
			t.Errorf("%s: err = %v, %d bytes", name, err, len(body))
		}
	}
}

func probeMedia(r *receiver, chat, id string) *httptest.ResponseRecorder {
	rec := httptest.NewRecorder()
	query := url.Values{"chat_id": {chat}, "id": {id}}.Encode()
	readHandler(r).ServeHTTP(rec, httptest.NewRequest(http.MethodHead, "/media?"+query, nil))
	return rec
}

func TestMediaProbeChecksTheIndexOnly(t *testing.T) {
	idx := testIndex(t)
	putMediaMessage(t, idx, "IMG", &waE2E.Message{ImageMessage: imageContent("a cat")})
	putMediaMessage(t, idx, "PTT", &waE2E.Message{AudioMessage: &waE2E.AudioMessage{Mimetype: proto.String("audio/ogg; codecs=opus"), PTT: proto.Bool(true),
		FileLength: proto.Uint64(900), DirectPath: proto.String("/v/t62/audio"), MediaKey: testKey, FileEncSHA256: testEncSum, FileSHA256: testSum}})
	putMediaMessage(t, idx, "DOC", &waE2E.Message{DocumentMessage: &waE2E.DocumentMessage{FileName: proto.String("plan.pdf"), Mimetype: proto.String("application/pdf"),
		DirectPath: proto.String("/v/t62/doc"), MediaKey: testKey, FileEncSHA256: testEncSum, FileSHA256: testSum}})
	once := imageContent("secret")
	once.ViewOnce = proto.Bool(true)
	putMediaMessage(t, idx, "ONCE", &waE2E.Message{ImageMessage: once})
	big := imageContent("big")
	big.FileLength = proto.Uint64(maxMediaBytes + 1)
	putMediaMessage(t, idx, "BIG", &waE2E.Message{ImageMessage: big})
	partial := imageContent("x")
	partial.MediaKey = nil
	putMediaMessage(t, idx, "OLD", &waE2E.Message{ImageMessage: partial})

	// No downloader and no connection at all: the probe never needs WhatsApp.
	dl := &fakeDownloader{connected: false}
	for _, r := range []*receiver{{index: idx}, {index: idx, media: dl}} {
		rec := probeMedia(r, chatWithMessage, "IMG")
		if rec.Code != http.StatusOK || rec.Body.Len() != 0 || rec.Header().Get("Content-Length") != "1234" || rec.Header().Get("Content-Type") != "image/jpeg" ||
			rec.Header().Get("X-WhatsApp-Kind") != "image" || rec.Header().Get("X-WhatsApp-Voice") != "" {
			t.Errorf("image probe: %d %q %v", rec.Code, rec.Body.String(), rec.Header())
		}
		rec = probeMedia(r, chatWithMessage, "PTT")
		if rec.Code != http.StatusOK || rec.Header().Get("Content-Length") != "900" || rec.Header().Get("X-WhatsApp-Voice") != "1" || rec.Header().Get("Content-Type") != "audio/ogg; codecs=opus" {
			t.Errorf("voice note probe: %d %v", rec.Code, rec.Header())
		}
		// A file whose length the sender did not state carries no Content-Length, so it cannot be mistaken for an empty file.
		rec = probeMedia(r, chatWithMessage, "DOC")
		if rec.Code != http.StatusOK || rec.Header().Get("Content-Length") != "" || rec.Header().Get("X-WhatsApp-File-Name") != "plan.pdf" {
			t.Errorf("document probe: %d %v", rec.Code, rec.Header())
		}
	}
	if dl.calls != 0 {
		t.Errorf("a probe must not download: %d calls", dl.calls)
	}

	r := &receiver{index: idx, media: dl}
	for _, c := range []struct {
		id     string
		status int
		reason string
	}{
		{"MISSING", http.StatusNotFound, "not_found"},
		{"ONCE", http.StatusForbidden, "hidden"},
		{"M1", http.StatusUnprocessableEntity, "no_media"},
		{"OLD", http.StatusUnprocessableEntity, "no_details"},
		{"BIG", http.StatusRequestEntityTooLarge, "too_large"},
	} {
		rec := probeMedia(r, chatWithMessage, c.id)
		if rec.Code != c.status || rec.Header().Get("X-WhatsApp-Reason") != c.reason {
			t.Errorf("%s: %d reason %q; want %d %q", c.id, rec.Code, rec.Header().Get("X-WhatsApp-Reason"), c.status, c.reason)
		}
		if get := askMedia(t, r, chatWithMessage, c.id); get.Code != c.status || get.Header().Get("X-WhatsApp-Reason") != c.reason {
			t.Errorf("%s GET: %d reason %q", c.id, get.Code, get.Header().Get("X-WhatsApp-Reason"))
		}
	}
	if rec := probeMedia(r, chatWithMessage, ""); rec.Code != http.StatusBadRequest || rec.Header().Get("X-WhatsApp-Reason") != "invalid" {
		t.Errorf("probe without id: %d", rec.Code)
	}
	// HEAD is allowed on /media only.
	rec := httptest.NewRecorder()
	readHandler(r).ServeHTTP(rec, httptest.NewRequest(http.MethodHead, "/status", nil))
	if rec.Code != http.StatusMethodNotAllowed {
		t.Errorf("HEAD /status: %d", rec.Code)
	}
}

// A real HTTP server shows what the host's client will actually see, which a response recorder cannot: a HEAD answer's
// Content-Length and headers, and a refusal's reason without a body.
func TestMediaRouteOverARealServer(t *testing.T) {
	idx := testIndex(t)
	putMediaMessage(t, idx, "IMG", &waE2E.Message{ImageMessage: imageContent("a cat")})
	putMediaMessage(t, idx, "DOC", &waE2E.Message{DocumentMessage: &waE2E.DocumentMessage{FileName: proto.String("plan.pdf"),
		DirectPath: proto.String("/v/t62/doc"), MediaKey: testKey, FileEncSHA256: testEncSum, FileSHA256: testSum}})
	once := imageContent("secret")
	once.ViewOnce = proto.Bool(true)
	putMediaMessage(t, idx, "ONCE", &waE2E.Message{ImageMessage: once})
	server := httptest.NewServer(readHandler(&receiver{index: idx, media: &fakeDownloader{connected: true, data: []byte("FILEBYTES")}}))
	defer server.Close()
	do := func(method, id string) (*http.Response, []byte) {
		query := url.Values{"chat_id": {chatWithMessage}, "id": {id}}.Encode()
		req, _ := http.NewRequest(method, server.URL+"/media?"+query, nil)
		res, err := http.DefaultClient.Do(req)
		if err != nil {
			t.Fatal(err)
		}
		defer res.Body.Close()
		body, _ := io.ReadAll(res.Body)
		return res, body
	}
	if res, body := do(http.MethodHead, "IMG"); res.StatusCode != 200 || len(body) != 0 || res.ContentLength != 1234 || res.Header.Get("X-WhatsApp-Kind") != "image" {
		t.Errorf("HEAD image: %d %d %v", res.StatusCode, res.ContentLength, res.Header)
	}
	if res, body := do(http.MethodHead, "DOC"); res.StatusCode != 200 || len(body) != 0 || res.ContentLength != -1 && res.ContentLength != 0 || res.Header.Get("Content-Length") != "" {
		t.Errorf("HEAD document with no indexed length: %d %d %v", res.StatusCode, res.ContentLength, res.Header)
	}
	if res, body := do(http.MethodHead, "ONCE"); res.StatusCode != http.StatusForbidden || len(body) != 0 || res.Header.Get("X-WhatsApp-Reason") != "hidden" {
		t.Errorf("HEAD view-once: %d %q %v", res.StatusCode, body, res.Header)
	}
	if res, body := do(http.MethodGet, "ONCE"); res.StatusCode != http.StatusForbidden || res.Header.Get("X-WhatsApp-Reason") != "hidden" || !strings.Contains(string(body), `"reason":"hidden"`) {
		t.Errorf("GET view-once: %d %q %v", res.StatusCode, body, res.Header)
	}
	if res, body := do(http.MethodGet, "IMG"); res.StatusCode != 200 || string(body) != "FILEBYTES" || res.ContentLength != 9 || res.Header.Get("Content-Type") != "image/jpeg" {
		t.Errorf("GET image: %d %q %v", res.StatusCode, body, res.Header)
	}
}

// A chat the owner hid or made send-only answers exactly like an unknown chat: the file is never opened, and the answer
// gives a reader nothing to probe with.
func TestMediaRouteRefusesRuleChats(t *testing.T) {
	idx := testIndex(t)
	putMediaMessage(t, idx, "IMG", &waE2E.Message{ImageMessage: imageContent("a cat")})
	r := &receiver{index: idx, media: &fakeDownloader{connected: true, data: []byte("PIXELS")}}
	for _, mode := range []string{modeHidden, modeSendOnly} {
		idx.privacy.set(nil, map[string]string{chatWithMessage: mode})
		query := url.Values{"chat_id": {chatWithMessage}, "id": {"IMG"}}.Encode()
		for _, method := range []string{http.MethodGet, http.MethodHead} {
			rec := httptest.NewRecorder()
			readHandler(r).ServeHTTP(rec, httptest.NewRequest(method, "/media?"+query, nil))
			if rec.Code != http.StatusNotFound || rec.Header().Get("X-WhatsApp-Reason") != "not_found" {
				t.Errorf("%s chat %s: %d reason %q; want not_found", mode, method, rec.Code, rec.Header().Get("X-WhatsApp-Reason"))
			}
		}
	}
	// Without a rule the same message still opens, so the refusal came from the rule alone.
	idx.privacy.set(nil, nil)
	if rec := askMedia(t, r, chatWithMessage, "IMG"); rec.Code != http.StatusOK {
		t.Errorf("a visible chat must still open its file: %d %s", rec.Code, rec.Body.String())
	}
}
