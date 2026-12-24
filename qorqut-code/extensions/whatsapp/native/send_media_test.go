package main

import (
	"bytes"
	"context"
	"crypto/sha256"
	"encoding/hex"
	"encoding/json"
	"errors"
	"io"
	"net/http"
	"net/http/httptest"
	"os"
	"path/filepath"
	"strconv"
	"strings"
	"testing"
	"time"

	"go.mau.fi/whatsmeow"
	"go.mau.fi/whatsmeow/proto/waE2E"
	"go.mau.fi/whatsmeow/types"
)

// uploadTransport records what a file send uploads and sends. Its upload reads the plaintext, so a test sees exactly the
// bytes the sender offered to WhatsApp, and no network is involved.
type uploadTransport struct {
	uploads    int
	mediaType  whatsmeow.MediaType
	uploaded   []byte
	uploadErr  error
	uploadResp whatsmeow.UploadResponse

	calls   int
	chat    types.JID
	message *waE2E.Message
	sendErr error
	atSend  func()
}

func (f *uploadTransport) IsConnected() bool                  { return true }
func (f *uploadTransport) IsLoggedIn() bool                   { return true }
func (f *uploadTransport) GenerateMessageID() types.MessageID { return "MEDIA-1" }

func (f *uploadTransport) UploadReader(_ context.Context, plaintext io.Reader, _ io.ReadWriteSeeker, mediaType whatsmeow.MediaType) (whatsmeow.UploadResponse, error) {
	f.uploads++
	f.mediaType = mediaType
	body, err := io.ReadAll(plaintext)
	if err != nil {
		return whatsmeow.UploadResponse{}, err
	}
	f.uploaded = body
	if f.uploadErr != nil {
		return whatsmeow.UploadResponse{}, f.uploadErr
	}
	return f.uploadResp, nil
}

func (f *uploadTransport) SendMessage(_ context.Context, chat types.JID, message *waE2E.Message, extra ...whatsmeow.SendRequestExtra) (whatsmeow.SendResponse, error) {
	f.calls++
	f.chat = chat
	f.message = message
	if f.atSend != nil {
		f.atSend()
	}
	if f.sendErr != nil {
		return whatsmeow.SendResponse{}, f.sendErr
	}
	return whatsmeow.SendResponse{ID: extra[0].ID, Timestamp: time.Now()}, nil
}

// contentHash is the lowercase hex SHA-256 a request names for one file.
func contentHash(content []byte) string {
	sum := sha256.Sum256(content)
	return hex.EncodeToString(sum[:])
}

// stageFile writes a file into the data directory's outbox under its own SHA-256, the way the host stages an approved
// file, and returns the hash the request names.
func stageFile(t *testing.T, dataDir string, content []byte) string {
	t.Helper()
	hash := contentHash(content)
	writeOutboxFile(t, dataDir, hash, content)
	return hash
}

func writeOutboxFile(t *testing.T, dataDir, name string, content []byte) {
	t.Helper()
	dir := filepath.Join(dataDir, "outbox")
	if err := os.MkdirAll(dir, 0700); err != nil {
		t.Fatal(err)
	}
	if err := os.WriteFile(filepath.Join(dir, name), content, 0600); err != nil {
		t.Fatal(err)
	}
}

// mediaRoute builds the managed handler for one index and data directory with its signing secret.
func mediaRoute(t *testing.T, idx *index, dataDir string, transport sendTransport) (http.Handler, []byte) {
	t.Helper()
	secret := bytes.Repeat([]byte("s"), 32)
	return managedHandler(newManagedSender(secret, &textSender{index: idx, client: transport}, dataDir)), secret
}

func testAccountRef(t *testing.T, idx *index) string {
	t.Helper()
	ref, err := idx.accountRef(context.Background())
	if err != nil {
		t.Fatal(err)
	}
	return ref
}

// postSendMedia signs and serves one file-send request on the managed socket.
func postSendMedia(t *testing.T, handler http.Handler, secret []byte, ref string, in sendMediaInput) *httptest.ResponseRecorder {
	t.Helper()
	body, err := json.Marshal(managedSendMediaInput{RequestID: in.RequestID, AccountRef: ref, ChatID: in.ChatID, Kind: in.Kind,
		FileSHA256: in.FileSHA256, Filename: in.Filename, Mime: in.Mime, Caption: in.Caption})
	if err != nil {
		t.Fatal(err)
	}
	stamp := strconv.FormatInt(time.Now().Unix(), 10)
	req := httptest.NewRequest(http.MethodPost, "/managed/send-media", bytes.NewReader(body))
	req.Header.Set(managedTimeHeader, stamp)
	req.Header.Set(managedSigHeader, hex.EncodeToString(managedSignature(secret, http.MethodPost, "/managed/send-media", stamp, body)))
	rec := httptest.NewRecorder()
	handler.ServeHTTP(rec, req)
	return rec
}

func decodeBody(t *testing.T, rec *httptest.ResponseRecorder) map[string]any {
	t.Helper()
	var out map[string]any
	if err := json.Unmarshal(rec.Body.Bytes(), &out); err != nil {
		t.Fatalf("answer %q is not JSON: %v", rec.Body.String(), err)
	}
	return out
}

func receiptOf(t *testing.T, out map[string]any) map[string]any {
	t.Helper()
	receipt, ok := out["receipt"].(map[string]any)
	if !ok {
		t.Fatalf("answer has no receipt: %v", out)
	}
	return receipt
}

// checkRefused proves a refusal happened before anything was reserved, uploaded or sent.
func checkRefused(t *testing.T, rec *httptest.ResponseRecorder, idx *index, transport *uploadTransport) {
	t.Helper()
	if rec.Code != http.StatusBadRequest {
		t.Fatalf("status %d, answer %s; want 400", rec.Code, rec.Body.String())
	}
	if sent, ok := decodeBody(t, rec)["sent"]; !ok || sent != false {
		t.Errorf("refusal answer %s must carry sent:false", rec.Body.String())
	}
	if n := sendRequestCount(t, idx); n != 0 {
		t.Errorf("refused request reserved %d send requests", n)
	}
	if transport.uploads != 0 || transport.calls != 0 {
		t.Errorf("refused request uploaded %d and sent %d times", transport.uploads, transport.calls)
	}
}

func TestManagedSendMediaRefusesBeforeSending(t *testing.T) {
	content := []byte("staged file content")
	cases := []struct {
		name   string
		change func(*sendMediaInput)
		setup  func(t *testing.T, dataDir, hash string)
	}{
		{"hash mismatch",
			func(in *sendMediaInput) { in.FileSHA256 = strings.Repeat("d", 64) },
			func(t *testing.T, dataDir, hash string) { writeOutboxFile(t, dataDir, hash, content) }},
		{"missing file",
			func(in *sendMediaInput) { in.FileSHA256 = strings.Repeat("e", 64) },
			nil},
		{"symlink",
			nil,
			func(t *testing.T, dataDir, hash string) {
				path := filepath.Join(dataDir, "outbox", hash)
				if err := os.Remove(path); err != nil {
					t.Fatal(err)
				}
				target := filepath.Join(dataDir, "outbox", "target")
				if err := os.WriteFile(target, content, 0600); err != nil {
					t.Fatal(err)
				}
				if err := os.Symlink(target, path); err != nil {
					t.Fatal(err)
				}
			}},
		{"empty file",
			func(in *sendMediaInput) { in.FileSHA256 = contentHash(nil) },
			func(t *testing.T, dataDir, hash string) { writeOutboxFile(t, dataDir, hash, nil) }},
		{"unknown kind",
			func(in *sendMediaInput) { in.Kind = "sticker" },
			nil},
		{"bad filename",
			func(in *sendMediaInput) { in.Filename = "photo/one.jpg" },
			nil},
	}
	for _, c := range cases {
		t.Run(c.name, func(t *testing.T) {
			idx := testIndex(t)
			dataDir := t.TempDir()
			transport := &uploadTransport{}
			handler, secret := mediaRoute(t, idx, dataDir, transport)
			in := sendMediaInput{RequestID: "req-media-refusal", ChatID: chatNoMessages, Kind: "image",
				FileSHA256: stageFile(t, dataDir, content), Filename: "photo.jpg", Mime: "image/jpeg"}
			if c.change != nil {
				c.change(&in)
			}
			if c.setup != nil {
				c.setup(t, dataDir, in.FileSHA256)
			}
			checkRefused(t, postSendMedia(t, handler, secret, testAccountRef(t, idx), in), idx, transport)
		})
	}
}

func TestSendMediaImage(t *testing.T) {
	idx := testIndex(t)
	dataDir := t.TempDir()
	content := []byte("image bytes that are not really a JPEG")
	hash := stageFile(t, dataDir, content)
	transport := &uploadTransport{uploadResp: whatsmeow.UploadResponse{
		URL: "https://media.example/image", DirectPath: "/direct/image", MediaKey: []byte("media-key"),
		FileEncSHA256: []byte("encrypted-hash"), FileSHA256: []byte("file-hash"), FileLength: uint64(len(content))}}
	handler, secret := mediaRoute(t, idx, dataDir, transport)
	in := sendMediaInput{RequestID: "req-image", ChatID: chatNoMessages, Kind: "image", FileSHA256: hash,
		Filename: "photo <1>.jpg", Mime: "image/jpeg", Caption: "Look & see"}
	transport.atSend = func() {
		if n := sendRequestCount(t, idx); n != 1 {
			t.Errorf("SendMessage ran with %d reserved requests; want 1", n)
		}
	}
	rec := postSendMedia(t, handler, secret, testAccountRef(t, idx), in)
	if rec.Code != http.StatusOK {
		t.Fatalf("status %d, answer %s", rec.Code, rec.Body.String())
	}
	receipt := receiptOf(t, decodeBody(t, rec))
	if receipt["state"] != "accepted" || receipt["indexed"] != true {
		t.Errorf("receipt %v; want an accepted, indexed send", receipt)
	}
	if receipt["fingerprint"] != in.fingerprint() || receipt["request_id"] != in.RequestID || receipt["chat_id"] != in.ChatID {
		t.Errorf("receipt %v does not name the approved request", receipt)
	}
	if transport.uploads != 1 || !bytes.Equal(transport.uploaded, content) || transport.mediaType != whatsmeow.MediaImage {
		t.Errorf("uploads=%d type=%v content=%q; want one image upload of the staged file", transport.uploads, transport.mediaType, transport.uploaded)
	}
	if transport.calls != 1 || transport.chat.String() != in.ChatID {
		t.Errorf("sends=%d chat=%s; want one send to %s", transport.calls, transport.chat, in.ChatID)
	}
	image := transport.message.GetImageMessage()
	if image == nil {
		t.Fatalf("message %v is not an image", transport.message)
	}
	if image.GetURL() != transport.uploadResp.URL || image.GetDirectPath() != transport.uploadResp.DirectPath ||
		!bytes.Equal(image.GetMediaKey(), transport.uploadResp.MediaKey) ||
		!bytes.Equal(image.GetFileEncSHA256(), transport.uploadResp.FileEncSHA256) ||
		!bytes.Equal(image.GetFileSHA256(), transport.uploadResp.FileSHA256) ||
		image.GetFileLength() != transport.uploadResp.FileLength {
		t.Errorf("image message %v does not carry the upload's fields", image)
	}
	if image.GetMimetype() != in.Mime || image.GetCaption() != in.Caption {
		t.Errorf("mimetype %q caption %q; want %q and %q", image.GetMimetype(), image.GetCaption(), in.Mime, in.Caption)
	}
	messageID, _ := receipt["message_id"].(string)
	var kind, text string
	var fromMe bool
	if err := idx.db.QueryRow("SELECT kind,text,from_me FROM messages WHERE chat_id=? AND id=?", in.ChatID, messageID).
		Scan(&kind, &text, &fromMe); err != nil {
		t.Fatalf("the sent message is not indexed: %v", err)
	}
	if kind != "image" || text != in.Caption || !fromMe {
		t.Errorf("indexed kind=%q text=%q from_me=%v; want image, the caption, from the owner", kind, text, fromMe)
	}
	if entries, err := os.ReadDir(filepath.Join(dataDir, "tmp")); err != nil || len(entries) != 0 {
		t.Errorf("upload temporary files left behind: %v, %v", entries, err)
	}
}

func TestSendMediaVoiceUsesPTT(t *testing.T) {
	idx := testIndex(t)
	dataDir := t.TempDir()
	content := []byte("voice bytes")
	transport := &uploadTransport{uploadResp: whatsmeow.UploadResponse{URL: "https://media.example/voice",
		DirectPath: "/direct/voice", MediaKey: []byte("key"), FileEncSHA256: []byte("enc"), FileSHA256: []byte("sha"),
		FileLength: uint64(len(content))}}
	handler, secret := mediaRoute(t, idx, dataDir, transport)
	in := sendMediaInput{RequestID: "req-voice", ChatID: chatNoMessages, Kind: "voice",
		FileSHA256: stageFile(t, dataDir, content), Filename: "note.ogg", Mime: "audio/ogg; codecs=opus"}
	rec := postSendMedia(t, handler, secret, testAccountRef(t, idx), in)
	if rec.Code != http.StatusOK {
		t.Fatalf("status %d, answer %s", rec.Code, rec.Body.String())
	}
	audio := transport.message.GetAudioMessage()
	if audio == nil || !audio.GetPTT() {
		t.Fatalf("message %v is not a voice note", transport.message)
	}
	if transport.mediaType != whatsmeow.MediaAudio || transport.uploads != 1 {
		t.Errorf("uploads=%d type=%v; want one audio upload", transport.uploads, transport.mediaType)
	}
	receipt := receiptOf(t, decodeBody(t, rec))
	messageID, _ := receipt["message_id"].(string)
	var kind string
	if err := idx.db.QueryRow("SELECT kind FROM messages WHERE chat_id=? AND id=?", in.ChatID, messageID).Scan(&kind); err != nil || kind != "audio" {
		t.Errorf("indexed kind=%q, %v; want a voice note indexed as audio", kind, err)
	}
}

func TestSendMediaAudioWithCaptionIsRefused(t *testing.T) {
	for _, kind := range []string{"audio", "voice"} {
		t.Run(kind, func(t *testing.T) {
			idx := testIndex(t)
			dataDir := t.TempDir()
			transport := &uploadTransport{}
			handler, secret := mediaRoute(t, idx, dataDir, transport)
			in := sendMediaInput{RequestID: "req-audio-caption", ChatID: chatNoMessages, Kind: kind,
				FileSHA256: stageFile(t, dataDir, []byte("audio bytes")), Filename: "note.ogg",
				Mime: "audio/ogg; codecs=opus", Caption: "a caption"}
			checkRefused(t, postSendMedia(t, handler, secret, testAccountRef(t, idx), in), idx, transport)
		})
	}
}

func TestSendMediaDocumentCarriesFilename(t *testing.T) {
	idx := testIndex(t)
	dataDir := t.TempDir()
	content := []byte("document bytes")
	transport := &uploadTransport{uploadResp: whatsmeow.UploadResponse{URL: "https://media.example/document",
		DirectPath: "/direct/document", MediaKey: []byte("key"), FileEncSHA256: []byte("enc"), FileSHA256: []byte("sha"),
		FileLength: uint64(len(content))}}
	handler, secret := mediaRoute(t, idx, dataDir, transport)
	in := sendMediaInput{RequestID: "req-document", ChatID: chatNoMessages, Kind: "document",
		FileSHA256: stageFile(t, dataDir, content), Filename: "report.pdf", Mime: "application/pdf", Caption: "Quarterly"}
	rec := postSendMedia(t, handler, secret, testAccountRef(t, idx), in)
	if rec.Code != http.StatusOK {
		t.Fatalf("status %d, answer %s", rec.Code, rec.Body.String())
	}
	document := transport.message.GetDocumentMessage()
	if document == nil {
		t.Fatalf("message %v is not a document", transport.message)
	}
	if document.GetFileName() != in.Filename || document.GetTitle() != in.Filename {
		t.Errorf("file name %q title %q; want both %q", document.GetFileName(), document.GetTitle(), in.Filename)
	}
	if document.GetCaption() != in.Caption || document.GetMimetype() != in.Mime {
		t.Errorf("caption %q mimetype %q; want %q and %q", document.GetCaption(), document.GetMimetype(), in.Caption, in.Mime)
	}
	if transport.mediaType != whatsmeow.MediaDocument {
		t.Errorf("upload type %v; want a document upload", transport.mediaType)
	}
}

func TestSendMediaRecordedRequestIsNotResent(t *testing.T) {
	idx := testIndex(t)
	dataDir := t.TempDir()
	transport := &uploadTransport{uploadResp: whatsmeow.UploadResponse{URL: "https://media.example/image",
		DirectPath: "/direct/image", MediaKey: []byte("key"), FileEncSHA256: []byte("enc"), FileSHA256: []byte("sha"), FileLength: 4}}
	handler, secret := mediaRoute(t, idx, dataDir, transport)
	ref := testAccountRef(t, idx)
	in := sendMediaInput{RequestID: "req-repeat", ChatID: chatNoMessages, Kind: "image",
		FileSHA256: stageFile(t, dataDir, []byte("same")), Filename: "photo.jpg", Mime: "image/jpeg", Caption: "Once"}
	first := postSendMedia(t, handler, secret, ref, in)
	if first.Code != http.StatusOK {
		t.Fatalf("first status %d, answer %s", first.Code, first.Body.String())
	}
	firstReceipt := receiptOf(t, decodeBody(t, first))
	second := postSendMedia(t, handler, secret, ref, in)
	if second.Code != http.StatusOK {
		t.Fatalf("second status %d, answer %s", second.Code, second.Body.String())
	}
	secondReceipt := receiptOf(t, decodeBody(t, second))
	if secondReceipt["message_id"] != firstReceipt["message_id"] || secondReceipt["state"] != "accepted" {
		t.Errorf("repeat receipt %v; want the first receipt", secondReceipt)
	}
	if transport.uploads != 1 || transport.calls != 1 {
		t.Errorf("repeat uploaded %d and sent %d times; want 1 and 1", transport.uploads, transport.calls)
	}
	conflict := in
	conflict.FileSHA256 = stageFile(t, dataDir, []byte("other"))
	third := postSendMedia(t, handler, secret, ref, conflict)
	if third.Code != http.StatusConflict {
		t.Fatalf("conflicting status %d, answer %s; want 409", third.Code, third.Body.String())
	}
	if sent, ok := decodeBody(t, third)["sent"]; !ok || sent != false {
		t.Errorf("conflict answer %s must carry sent:false", third.Body.String())
	}
	if transport.uploads != 1 || transport.calls != 1 {
		t.Errorf("conflict uploaded %d and sent %d times; want no second send", transport.uploads, transport.calls)
	}
}

func TestSendMediaSendFailureStaysUnknown(t *testing.T) {
	idx := testIndex(t)
	dataDir := t.TempDir()
	transport := &uploadTransport{sendErr: errors.New("network failure"),
		uploadResp: whatsmeow.UploadResponse{URL: "https://media.example/image", DirectPath: "/direct/image",
			MediaKey: []byte("key"), FileEncSHA256: []byte("enc"), FileSHA256: []byte("sha"), FileLength: 4}}
	handler, secret := mediaRoute(t, idx, dataDir, transport)
	ref := testAccountRef(t, idx)
	in := sendMediaInput{RequestID: "req-failed", ChatID: chatNoMessages, Kind: "image",
		FileSHA256: stageFile(t, dataDir, []byte("same")), Filename: "photo.jpg", Mime: "image/jpeg"}
	rec := postSendMedia(t, handler, secret, ref, in)
	if rec.Code != http.StatusOK {
		t.Fatalf("status %d, answer %s", rec.Code, rec.Body.String())
	}
	if receipt := receiptOf(t, decodeBody(t, rec)); receipt["state"] != "unknown" {
		t.Errorf("receipt %v; want an unknown outcome", receipt)
	}
	var state string
	if err := idx.db.QueryRow("SELECT state FROM send_requests WHERE request_id=?", in.RequestID).Scan(&state); err != nil || state != "unknown" {
		t.Errorf("recorded state %q, %v; want unknown", state, err)
	}
	again := postSendMedia(t, handler, secret, ref, in)
	if again.Code != http.StatusOK {
		t.Fatalf("repeat status %d, answer %s", again.Code, again.Body.String())
	}
	if receipt := receiptOf(t, decodeBody(t, again)); receipt["state"] != "unknown" {
		t.Errorf("repeat receipt %v; want the recorded unknown outcome", receipt)
	}
	if transport.uploads != 1 || transport.calls != 1 {
		t.Errorf("an unknown send uploaded %d and sent %d times; it must never be resent", transport.uploads, transport.calls)
	}
}

func TestSendMediaFingerprintVectors(t *testing.T) {
	for _, c := range []struct {
		name string
		in   sendMediaInput
		want string
	}{
		{"image", sendMediaInput{ChatID: "15551234567@s.whatsapp.net", Kind: "image", FileSHA256: strings.Repeat("a", 64),
			Filename: "photo <1>.jpg", Mime: "image/jpeg", Caption: "Look & see"},
			"b74809fcfb049f261682be5907ce7e24bdd06f5ce25d364bb8524bd2fa6718ea"},
		{"voice", sendMediaInput{ChatID: "123-456@g.us", Kind: "voice", FileSHA256: strings.Repeat("0123456789abcdef", 4),
			Filename: "note.ogg", Mime: "audio/ogg; codecs=opus"},
			"2f153fdc34920686ec10f42ea1dffccd15dd9a36d3fce4e26e534460a1ed179d"},
	} {
		if got := c.in.fingerprint(); got != c.want {
			t.Errorf("%s fingerprint = %s; want %s", c.name, got, c.want)
		}
	}
}
