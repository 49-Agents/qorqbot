package main

import (
	"context"
	"encoding/json"
	"fmt"
	"net/http"
	"net/http/httptest"
	"net/url"
	"os"
	"path/filepath"
	"strings"
	"testing"
	"time"

	"go.mau.fi/whatsmeow"
	"go.mau.fi/whatsmeow/proto/waCommon"
	"go.mau.fi/whatsmeow/proto/waE2E"
	"go.mau.fi/whatsmeow/proto/waHistorySync"
	"go.mau.fi/whatsmeow/proto/waWeb"
	"go.mau.fi/whatsmeow/store"
	"go.mau.fi/whatsmeow/types"
	"go.mau.fi/whatsmeow/types/events"
	waLog "go.mau.fi/whatsmeow/util/log"
	"google.golang.org/protobuf/proto"
)

const (
	ruleJID     = "15550000031@s.whatsapp.net"
	ruleLID     = "1203630000000031@lid" // the same chat under its LID.
	sendOnlyJID = "15550000032@s.whatsapp.net"
	sendOnlyLID = "1203630000000032@lid"
)

func writePrivacyFile(t *testing.T, body string) string {
	t.Helper()
	path := filepath.Join(t.TempDir(), "privacy.json")
	if err := os.WriteFile(path, []byte(body), 0600); err != nil {
		t.Fatal(err)
	}
	return path
}

// privacyJSON is one rule file in the shape the host writes it.
func privacyJSON(t *testing.T, rules ...privacyRule) string {
	t.Helper()
	body, err := json.Marshal(privacyFile{Version: privacyVersion, Chats: rules})
	if err != nil {
		t.Fatal(err)
	}
	return string(body)
}

// ruleReceiver is a receiver over the shared test index with its rules loaded from a file, exactly as the helper loads
// them at start. The client may be nil; when it is set, the rules expand through its local store.
func ruleReceiver(t *testing.T, idx *index, client *whatsmeow.Client, rules ...privacyRule) *receiver {
	t.Helper()
	r := &receiver{ctx: context.Background(), index: idx, client: client}
	r.privacyPath = writePrivacyFile(t, privacyJSON(t, rules...))
	if err := r.loadPrivacy(context.Background(), r.privacyPath); err != nil {
		t.Fatal(err)
	}
	return r
}

// fakeLIDStore is the one lookup this side makes in the linked device's store: the other id of a chat. A test adds a
// pair to the map at any time, which is how a LID learned after the rules were loaded is modelled.
type fakeLIDStore map[string]string

func (s fakeLIDStore) PutManyLIDMappings(context.Context, []store.LIDMapping) error { return nil }
func (s fakeLIDStore) PutLIDMapping(context.Context, types.JID, types.JID) error    { return nil }
func (s fakeLIDStore) GetPNForLID(_ context.Context, lid types.JID) (types.JID, error) {
	return s.other(lid)
}
func (s fakeLIDStore) GetLIDForPN(_ context.Context, pn types.JID) (types.JID, error) {
	return s.other(pn)
}
func (s fakeLIDStore) GetManyLIDsForPNs(context.Context, []types.JID) (map[types.JID]types.JID, error) {
	return nil, nil
}
func (s fakeLIDStore) other(jid types.JID) (types.JID, error) {
	if alt, ok := s[jid.ToNonAD().String()]; ok {
		return types.ParseJID(alt)
	}
	return types.EmptyJID, nil
}

// storeClient is a client over a local store that knows the given id pairs and belongs to the shared test account. It is
// never connected: everything a test needs is read from the store or built by the test itself.
func storeClient(t *testing.T, ids fakeLIDStore) *whatsmeow.Client {
	t.Helper()
	account, err := types.ParseJID(testAccount)
	if err != nil {
		t.Fatal(err)
	}
	return whatsmeow.NewClient(&store.Device{ID: &account, LIDs: ids}, waLog.Noop)
}

func jidOf(t *testing.T, id string) types.JID {
	t.Helper()
	jid, err := types.ParseJID(id)
	if err != nil {
		t.Fatalf("chat id %q: %v", id, err)
	}
	return jid
}

// textEvent is one message on a chat, as WhatsApp reports it: live or from history.
func textEvent(t *testing.T, chat, id, text string) *events.Message {
	t.Helper()
	jid := jidOf(t, chat)
	return &events.Message{Info: types.MessageInfo{MessageSource: types.MessageSource{Chat: jid, Sender: jid},
		ID: id, Timestamp: time.Unix(100, 0)}, Message: &waE2E.Message{Conversation: proto.String(text)}}
}

// historyEvent is one synced conversation with the given messages, as the linked device reports them.
func historyEvent(t *testing.T, chat, name string, ids ...string) *events.HistorySync {
	t.Helper()
	conversation := &waHistorySync.Conversation{ID: proto.String(chat), Name: proto.String(name)}
	for _, id := range ids {
		conversation.Messages = append(conversation.Messages, &waHistorySync.HistorySyncMsg{Message: &waWeb.WebMessageInfo{
			Key:              &waCommon.MessageKey{ID: proto.String(id), RemoteJID: proto.String(chat)},
			Message:          &waE2E.Message{Conversation: proto.String("history of " + chat)},
			MessageTimestamp: proto.Uint64(50)}})
	}
	return &events.HistorySync{Data: &waHistorySync.HistorySync{Conversations: []*waHistorySync.Conversation{conversation}}}
}

func countRows(t *testing.T, idx *index, statement string, args ...any) int {
	t.Helper()
	var n int
	if err := idx.db.QueryRow(statement, args...).Scan(&n); err != nil {
		t.Fatalf("%s: %v", statement, err)
	}
	return n
}

// messageCount is how many message rows a chat kept.
func messageCount(t *testing.T, idx *index, chat string) int {
	t.Helper()
	return countRows(t, idx, "SELECT COUNT(*) FROM messages WHERE chat_id=?", chat)
}

// storeOlder is one message with a media row, of the kind the index held before the owner made a chat private.
func storeOlder(t *testing.T, idx *index, chat, id string) {
	t.Helper()
	m := message{ChatID: chat, ID: id, Sender: chat, Kind: "image", Text: "older " + chat, State: "active", Source: "history",
		SentAt: 50, version: 50000, media: &mediaDetails{Kind: "image", MimeType: "image/jpeg", FileLength: 12,
			MediaType: string(whatsmeow.MediaImage), DirectPath: "/v/t62/rule", MediaKey: testKey, FileEncSHA256: testEncSum, FileSHA256: testSum}}
	if err := idx.put(context.Background(), m); err != nil {
		t.Fatal(err)
	}
}

// readChats asks the read socket for one page of chats and returns the objects exactly as an agent would see them.
func readChats(t *testing.T, r *receiver, query string) []map[string]any {
	t.Helper()
	target := "/chats?limit=100"
	if query != "" {
		target += "&query=" + url.QueryEscape(query)
	}
	rec := httptest.NewRecorder()
	readHandler(r).ServeHTTP(rec, httptest.NewRequest(http.MethodGet, target, nil))
	if rec.Code != http.StatusOK {
		t.Fatalf("chats: %d %s", rec.Code, rec.Body.String())
	}
	var out struct {
		Chats []map[string]any `json:"chats"`
	}
	if err := json.Unmarshal(rec.Body.Bytes(), &out); err != nil {
		t.Fatal(err)
	}
	return out.Chats
}

func findChat(chats []map[string]any, id string) map[string]any {
	for _, c := range chats {
		if c["id"] == id {
			return c
		}
	}
	return nil
}

// readBody is one read-socket answer as an agent receives it.
func readBody(t *testing.T, r *receiver, target string) (int, string) {
	t.Helper()
	rec := httptest.NewRecorder()
	readHandler(r).ServeHTTP(rec, httptest.NewRequest(http.MethodGet, target, nil))
	return rec.Code, rec.Body.String()
}

func TestPrivacyRuleMatchesBothIds(t *testing.T) {
	cases := []struct {
		name  string
		rule  privacyRule
		other string // the id the message arrives on
	}{
		{"rule on the JID", privacyRule{ChatID: ruleJID, Aliases: []string{ruleLID}, Mode: modeHidden}, ruleLID},
		{"rule on the LID", privacyRule{ChatID: ruleLID, Aliases: []string{ruleJID}, Mode: modeHidden}, ruleJID},
	}
	for _, c := range cases {
		t.Run(c.name, func(t *testing.T) {
			idx := testIndex(t)
			r := ruleReceiver(t, idx, nil, c.rule)
			ctx := context.Background()
			for _, id := range []string{c.rule.ChatID, c.other} {
				if got := r.mode(ctx, id); got != modeHidden {
					t.Errorf("mode(%s) = %q; want hidden", id, got)
				}
			}
			if got := r.mode(ctx, chatWithMessage); got != modeVisible {
				t.Errorf("an unlisted chat is visible, got %q", got)
			}
			r.record(ctx, textEvent(t, c.other, "RULE1", "secret"), "live", false)
			if n := messageCount(t, idx, c.other); n != 0 {
				t.Errorf("a hidden message was stored on %s: %d rows", c.other, n)
			}
		})
	}
}

func TestPrivacyExpandsStoreAlias(t *testing.T) {
	idx := testIndex(t)
	ids := fakeLIDStore{ruleJID: ruleLID, ruleLID: ruleJID}
	r := ruleReceiver(t, idx, storeClient(t, ids), privacyRule{ChatID: ruleJID, Mode: modeHidden})
	ctx := context.Background()
	if got := r.index.privacy.lookup(ruleLID); got != modeHidden {
		t.Fatalf("the rule must cover the LID the store knows: %q", got)
	}
	r.record(ctx, textEvent(t, ruleLID, "LID1", "secret"), "live", false)
	if n := messageCount(t, idx, ruleLID); n != 0 {
		t.Errorf("a message on the LID of a hidden chat was stored: %d rows", n)
	}
}

func TestPrivacyLearnsLidArrivingLater(t *testing.T) {
	idx := testIndex(t)
	ids := fakeLIDStore{}
	r := ruleReceiver(t, idx, storeClient(t, ids), privacyRule{ChatID: ruleJID, Mode: modeHidden})
	ctx := context.Background()
	if got := r.index.privacy.lookup(ruleLID); got != modeVisible {
		t.Fatalf("the store knows no LID yet: %q", got)
	}
	// WhatsApp learns the LID only after the rules were loaded. The message still must not be stored, and the id must
	// join the expanded set so every later query filters it too.
	ids[ruleJID], ids[ruleLID] = ruleLID, ruleJID
	r.record(ctx, textEvent(t, ruleLID, "LATE1", "secret"), "live", false)
	if n := messageCount(t, idx, ruleLID); n != 0 {
		t.Errorf("a hidden chat learned late was stored: %d rows", n)
	}
	if got := r.index.privacy.lookup(ruleLID); got != modeHidden {
		t.Errorf("the learned LID must join the expanded set: %q", got)
	}
}

func TestLoadPrivacyRules(t *testing.T) {
	valid := `{"version":1,"chats":[{"chat_id":"` + ruleJID + `","aliases":["` + ruleLID + `"],"mode":"send_only","name":"Owner panel name"}]}`
	path := writePrivacyFile(t, valid)
	rules, err := loadPrivacyRules(path)
	if err != nil {
		t.Fatalf("valid file: %v", err)
	}
	if len(rules) != 1 || rules[0].ChatID != ruleJID || rules[0].Mode != modeSendOnly || len(rules[0].Aliases) != 1 || rules[0].Aliases[0] != ruleLID {
		t.Errorf("rules = %+v", rules)
	}

	if rules, err = loadPrivacyRules(filepath.Join(t.TempDir(), "absent.json")); err != nil || rules != nil {
		t.Errorf("a missing file means no rules: %+v, %v", rules, err)
	}

	var many strings.Builder
	many.WriteString(`{"version":1,"chats":[`)
	for i := 0; i <= privacyMaxIDs; i++ {
		if i > 0 {
			many.WriteString(",")
		}
		fmt.Fprintf(&many, `{"chat_id":"%d@s.whatsapp.net","mode":"hidden"}`, i)
	}
	many.WriteString("]}")

	invalid := map[string]string{
		"not json":         `{"version":1,`,
		"wrong version":    `{"version":2,"chats":[]}`,
		"no version":       `{"chats":[]}`,
		"visible mode":     `{"version":1,"chats":[{"chat_id":"` + ruleJID + `","mode":"visible"}]}`,
		"unknown mode":     `{"version":1,"chats":[{"chat_id":"` + ruleJID + `","mode":"private"}]}`,
		"empty chat id":    `{"version":1,"chats":[{"chat_id":"","mode":"hidden"}]}`,
		"long chat id":     `{"version":1,"chats":[{"chat_id":"` + strings.Repeat("a", privacyMaxID+1) + `","mode":"hidden"}]}`,
		"long alias":       `{"version":1,"chats":[{"chat_id":"` + ruleJID + `","aliases":["` + strings.Repeat("a", privacyMaxID+1) + `"],"mode":"hidden"}]}`,
		"too many entries": many.String(),
	}
	for name, body := range invalid {
		if _, err = loadPrivacyRules(writePrivacyFile(t, body)); err != errPrivacyRules {
			t.Errorf("%s: err = %v; want the fixed invalid-file error", name, err)
		}
	}
}

func TestPrivacyInvalidFileIsFatalAndReloadKeepsRules(t *testing.T) {
	idx := testIndex(t)
	r := ruleReceiver(t, idx, nil, privacyRule{ChatID: ruleJID, Mode: modeHidden})
	ctx := context.Background()

	bad := writePrivacyFile(t, "{not json")
	err := r.loadPrivacy(ctx, bad)
	if err != errPrivacyRules {
		t.Fatalf("an invalid file at start must be the fixed fatal error, got %v", err)
	}
	if strings.Contains(err.Error(), bad) || strings.Contains(err.Error(), ruleJID) {
		t.Errorf("the fatal message must name neither the path nor an id: %q", err)
	}

	// A SIGHUP with an unusable file keeps the previous rules and does not end the process.
	r.privacyPath = bad
	r.reloadPrivacy(ctx)
	if got := r.index.privacy.lookup(ruleJID); got != modeHidden {
		t.Errorf("an invalid reload must keep the previous rules: %q", got)
	}

	// A later valid file replaces them.
	r.privacyPath = writePrivacyFile(t, privacyJSON(t, privacyRule{ChatID: sendOnlyJID, Mode: modeSendOnly}))
	r.reloadPrivacy(ctx)
	if got := r.index.privacy.lookup(ruleJID); got != modeVisible {
		t.Errorf("a valid reload must replace the rules: %q", got)
	}
	if got := r.index.privacy.lookup(sendOnlyJID); got != modeSendOnly {
		t.Errorf("the new rule must apply: %q", got)
	}
}

func TestHiddenChatStoresNothing(t *testing.T) {
	idx := testIndex(t)
	r := ruleReceiver(t, idx, storeClient(t, fakeLIDStore{}), privacyRule{ChatID: ruleJID, Aliases: []string{ruleLID}, Mode: modeHidden})
	ctx := context.Background()

	r.record(ctx, textEvent(t, ruleLID, "LIVE1", "live secret"), "live", false)
	// A synced history batch: the hidden conversation's chat row and messages are both skipped, while the visible
	// conversation in the same batch is still indexed.
	visible := "15550000011@s.whatsapp.net"
	history := historyEvent(t, ruleLID, "Hidden name", "HID1")
	history.Data.Conversations = append(history.Data.Conversations,
		&waHistorySync.Conversation{ID: proto.String(visible), Name: proto.String("Visible chat"),
			Messages: []*waHistorySync.HistorySyncMsg{{Message: &waWeb.WebMessageInfo{
				Key:              &waCommon.MessageKey{ID: proto.String("VIS1"), RemoteJID: proto.String(visible)},
				Message:          &waE2E.Message{Conversation: proto.String("visible history")},
				MessageTimestamp: proto.Uint64(60)}}}})
	r.event(history)
	if got := r.historyBatches.Load(); got != 1 {
		t.Errorf("history batches = %d; the batch must still be counted", got)
	}

	for _, id := range []string{ruleJID, ruleLID} {
		if n := messageCount(t, idx, id); n != 0 {
			t.Errorf("hidden chat %s kept %d messages", id, n)
		}
		if n := countRows(t, idx, "SELECT COUNT(*) FROM changes WHERE chat_id=?", id); n != 0 {
			t.Errorf("hidden chat %s kept %d changes", id, n)
		}
		if n := countRows(t, idx, "SELECT COUNT(*) FROM chats WHERE id=?", id); n != 0 {
			t.Errorf("hidden chat %s kept a chat row", id)
		}
	}
	if n := messageCount(t, idx, visible); n != 1 {
		t.Errorf("the visible conversation must still be indexed: %d messages", n)
	}

	page, err := idx.chats(ctx, "", "", 0, 100)
	if err != nil {
		t.Fatal(err)
	}
	if findChat(readChats(t, r, ""), ruleJID) != nil || findChat(readChats(t, r, ""), ruleLID) != nil {
		t.Error("a hidden chat must not be listed")
	}
	if len(page.Chats) == 0 {
		t.Error("the other chats must still be listed")
	}
	for _, c := range page.Chats {
		if c.ID == ruleJID || c.ID == ruleLID {
			t.Errorf("hidden chat %s in the chat page", c.ID)
		}
	}
	messages, err := idx.messages(ctx, ruleJID, "", "", 50)
	if err != nil || len(messages.Messages) != 0 {
		t.Errorf("messages of a hidden chat: %+v, %v", messages.Messages, err)
	}
	// The same empty page an unknown chat gets, so an agent cannot probe for a hidden chat.
	if code, hidden := readBody(t, r, "/messages?chat_id="+url.QueryEscape(ruleJID)); code != http.StatusOK {
		t.Errorf("hidden chat messages: %d %s", code, hidden)
	} else if unknownCode, unknown := readBody(t, r, "/messages?chat_id="+url.QueryEscape("15550000099@s.whatsapp.net")); unknownCode != code || unknown != hidden {
		t.Errorf("a hidden chat must answer like an unknown one: %q vs %q", hidden, unknown)
	}
	found, err := idx.messages(ctx, "", "secret", "", 50)
	if err != nil {
		t.Fatal(err)
	}
	for _, m := range found.Messages {
		if m.ChatID == ruleJID || m.ChatID == ruleLID {
			t.Errorf("search returned a hidden message: %+v", m)
		}
	}
	changes, err := idx.changes(ctx, 0, 50)
	if err != nil {
		t.Fatal(err)
	}
	for _, c := range changes.Changes {
		if c.Message.ChatID == ruleJID || c.Message.ChatID == ruleLID {
			t.Errorf("changes returned a hidden message: %+v", c.Message)
		}
	}

	if listed, err := idx.chatListed(ctx, ruleJID); err != nil || listed {
		t.Errorf("a hidden chat must not be listed for sending: %v, %v", listed, err)
	}
	if out := managedChat(t, idx, ruleJID); out["known"] != false || out["name"] != "" {
		t.Errorf("a hidden chat must look unknown to the managed lookup: %+v", out)
	}
	if rec := askMedia(t, r, ruleJID, "LIVE1"); rec.Code != http.StatusNotFound || rec.Header().Get("X-WhatsApp-Reason") != "not_found" {
		t.Errorf("media of a hidden chat: %d %q", rec.Code, rec.Header().Get("X-WhatsApp-Reason"))
	}

	// Status counts follow the purge and never name a rule.
	code, body := readBody(t, r, "/status")
	if code != http.StatusOK {
		t.Fatalf("status: %d %s", code, body)
	}
	for _, text := range []string{ruleJID, ruleLID, "hidden", "send_only"} {
		if strings.Contains(body, text) {
			t.Errorf("status reveals %q: %s", text, body)
		}
	}
	var status struct {
		IndexedMessages int `json:"indexed_messages"`
	}
	if err := json.Unmarshal([]byte(body), &status); err != nil {
		t.Fatal(err)
	}
	if want := countRows(t, idx, "SELECT COUNT(*) FROM messages"); status.IndexedMessages != want {
		t.Errorf("indexed_messages = %d; want %d", status.IndexedMessages, want)
	}
}

func TestSendOnlyChat(t *testing.T) {
	idx := testIndex(t)
	r := ruleReceiver(t, idx, storeClient(t, fakeLIDStore{sendOnlyJID: sendOnlyLID, sendOnlyLID: sendOnlyJID}),
		privacyRule{ChatID: sendOnlyJID, Aliases: []string{sendOnlyLID}, Mode: modeSendOnly})
	ctx := context.Background()
	// WhatsApp's own conversation list named the chat before the owner made it send-only.
	if err := idx.nameChat(ctx, sendOnlyJID, "Owner's favourite"); err != nil {
		t.Fatal(err)
	}

	r.record(ctx, textEvent(t, sendOnlyLID, "SO1", "private"), "live", false)
	r.event(historyEvent(t, sendOnlyJID, "Renamed", "SO2"))
	for _, id := range []string{sendOnlyJID, sendOnlyLID} {
		if n := messageCount(t, idx, id); n != 0 {
			t.Errorf("send-only chat %s stored %d messages", id, n)
		}
	}
	if n := countRows(t, idx, "SELECT COUNT(*) FROM messages"); n == 0 {
		t.Error("the shared test message must still be stored")
	}

	// It is listed by name and id, with its other id, no message time and the send-only mark. The history sync above
	// may still rename it: a send-only chat is listed, never read.
	chats := readChats(t, r, "")
	c := findChat(chats, sendOnlyJID)
	if c == nil {
		t.Fatalf("a send-only chat must be listed: %+v", chats)
	}
	if c["name"] != "Renamed" {
		t.Errorf("name = %v; a send-only chat keeps its name", c["name"])
	}
	aliases, ok := c["aliases"].([]any)
	if !ok || len(aliases) != 1 || aliases[0] != sendOnlyLID {
		t.Errorf("aliases = %v", c["aliases"])
	}
	if c["send_only"] != true {
		t.Errorf("send_only = %v", c["send_only"])
	}
	if c["last_message_at"] != float64(0) {
		t.Errorf("last_message_at = %v", c["last_message_at"])
	}
	all := readChats(t, r, "")
	if c := findChat(all, chatWithMessage); c == nil || c["send_only"] != nil {
		t.Errorf("a visible chat must not be marked send-only: %+v", c)
	} else if aliases, ok := c["aliases"].([]any); !ok || len(aliases) != 0 {
		t.Errorf("a chat with no other id has an empty alias list: %v", c["aliases"])
	}
	if c := findChat(all, chatNoMessages); c == nil {
		t.Errorf("a group must stay listed: %+v", all)
	} else if aliases, ok := c["aliases"].([]any); !ok || len(aliases) != 0 {
		t.Errorf("a group has an empty alias list: %v", c["aliases"])
	}

	// Sending is allowed; nothing of the sent text reaches the index and no repair sentence claims a failure.
	transport := &fakeTransport{}
	sender := &textSender{index: idx, client: transport}
	res, err := sender.send(ctx, sendInput{ChatID: sendOnlyJID, Text: "hello owner", RequestID: "req-send-only"})
	if err != nil || res.State != "accepted" || transport.calls != 1 {
		t.Fatalf("send = %+v, %v; calls=%d", res, err, transport.calls)
	}
	if res.Indexed || strings.Contains(res.Detail, "Local indexing failed") {
		t.Errorf("send-only receipt = %+v", res)
	}
	if n := messageCount(t, idx, sendOnlyJID); n != 0 {
		t.Errorf("a send to a send-only chat was indexed: %d messages", n)
	}
	found, err := idx.messages(ctx, "", "hello owner", "", 50)
	if err != nil || len(found.Messages) != 0 {
		t.Errorf("search found the text sent to a send-only chat: %+v, %v", found.Messages, err)
	}

	// Reading it answers exactly like an unknown chat, so an agent cannot probe for it either.
	code, body := readBody(t, r, "/messages?chat_id="+url.QueryEscape(sendOnlyJID))
	unknownCode, unknown := readBody(t, r, "/messages?chat_id="+url.QueryEscape("15550000099@s.whatsapp.net"))
	if code != http.StatusOK || unknownCode != code || unknown != body {
		t.Errorf("a send-only chat must answer like an unknown one: %d %q vs %d %q", code, body, unknownCode, unknown)
	}

	// An outgoing message synced from the account confirms the receipt from the event itself, because that chat keeps
	// no message row whose sent_at the ordinary confirmation reads.
	if _, err := idx.db.Exec(`INSERT INTO send_requests(request_id,fingerprint,chat_id,message_id,state,sender,created_at)
 VALUES('req-pending','f',?,?,'unknown',?,1)`, sendOnlyJID, "PEND1", testAccount); err != nil {
		t.Fatal(err)
	}
	pending := textEvent(t, sendOnlyJID, "PEND1", "hello owner")
	pending.Info.IsFromMe = true
	pending.Info.Sender = jidOf(t, testAccount)
	r.record(ctx, pending, "live", false)
	rec, err := idx.sendRecord(ctx, "req-pending")
	if err != nil {
		t.Fatal(err)
	}
	if rec.State != "accepted" || rec.SentAt != 100 || rec.sender != testAccount {
		t.Errorf("receipt = %+v; want accepted at the event time", rec)
	}
	if n := messageCount(t, idx, sendOnlyJID); n != 0 {
		t.Errorf("the confirmed send was indexed in a send-only chat: %d messages", n)
	}
	if n := countRows(t, idx, "SELECT COUNT(*) FROM changes WHERE chat_id=?", sendOnlyJID); n != 0 {
		t.Errorf("a send-only chat produced %d change rows", n)
	}
}

func TestPrivacyPurge(t *testing.T) {
	idx := testIndex(t)
	ctx := context.Background()
	for _, chat := range []string{ruleJID, ruleLID, sendOnlyJID, sendOnlyLID} {
		storeOlder(t, idx, chat, "OLD-"+chat)
	}
	if err := idx.nameChat(ctx, ruleJID, "Hidden name"); err != nil {
		t.Fatal(err)
	}
	if err := idx.nameChat(ctx, sendOnlyJID, "Send-only name"); err != nil {
		t.Fatal(err)
	}
	if _, err := idx.db.Exec(`INSERT INTO send_requests(request_id,fingerprint,chat_id,message_id,state,sender,created_at)
 VALUES('req-kept','f',?,?,'unknown',?,1)`, ruleJID, "OLD-"+ruleJID, testAccount); err != nil {
		t.Fatal(err)
	}

	r := &receiver{ctx: ctx, index: idx}
	r.privacyPath = writePrivacyFile(t, privacyJSON(t,
		privacyRule{ChatID: ruleJID, Aliases: []string{ruleLID}, Mode: modeHidden},
		privacyRule{ChatID: sendOnlyJID, Aliases: []string{sendOnlyLID}, Mode: modeSendOnly}))
	if err := r.loadPrivacy(ctx, r.privacyPath); err != nil {
		t.Fatal(err)
	}
	through := append([]string{ruleJID, ruleLID}, sendOnlyJID, sendOnlyLID)
	for _, id := range through {
		if n := messageCount(t, idx, id); n != 0 {
			t.Errorf("%s kept %d messages", id, n)
		}
		if n := countRows(t, idx, "SELECT COUNT(*) FROM changes WHERE chat_id=?", id); n != 0 {
			t.Errorf("%s kept %d changes", id, n)
		}
		if n := countRows(t, idx, "SELECT COUNT(*) FROM media WHERE chat_id=?", id); n != 0 {
			t.Errorf("%s kept %d media rows", id, n)
		}
	}
	for _, id := range []string{ruleJID, ruleLID} {
		if n := countRows(t, idx, "SELECT COUNT(*) FROM chats WHERE id=?", id); n != 0 {
			t.Errorf("hidden chat %s kept its chat row", id)
		}
	}
	if n := countRows(t, idx, "SELECT COUNT(*) FROM chats WHERE id=?", sendOnlyJID); n != 1 {
		t.Errorf("a send-only chat keeps the row it is listed by: %d", n)
	}
	if n := countRows(t, idx, "SELECT COUNT(*) FROM send_requests"); n != 1 {
		t.Errorf("send receipts must stay: %d", n)
	}
	if n := messageCount(t, idx, chatWithMessage); n != 1 {
		t.Errorf("untouched chats must keep their messages: %d", n)
	}
}

// The rules are part of every query, not a filter after it: rows of a ruled chat are already gone from the answer, so a
// page still comes back full and its cursor still points at a row the reader may continue from.
func TestRuleRowsAreFilteredFromReads(t *testing.T) {
	idx := testIndex(t)
	ctx := context.Background()
	storeOlder(t, idx, ruleJID, "HID")
	storeOlder(t, idx, sendOnlyJID, "SO")
	storeOlder(t, idx, "15550000011@s.whatsapp.net", "VIS1")
	storeOlder(t, idx, "15550000012@s.whatsapp.net", "VIS2")
	if err := idx.nameChat(ctx, sendOnlyJID, "Send-only name"); err != nil {
		t.Fatal(err)
	}
	// No purge ran: the rows are still there and only the query keeps them out.
	idx.privacy.set([]privacyRule{{ChatID: ruleJID, Mode: modeHidden}, {ChatID: sendOnlyJID, Mode: modeSendOnly}},
		map[string]string{ruleJID: modeHidden, sendOnlyJID: modeSendOnly})
	r := &receiver{ctx: ctx, index: idx}

	for _, id := range []string{ruleJID, sendOnlyJID} {
		page, err := idx.messages(ctx, id, "", "", 50)
		if err != nil || len(page.Messages) != 0 {
			t.Errorf("messages of %s: %+v, %v", id, page.Messages, err)
		}
		if code, body := readBody(t, r, "/messages?chat_id="+url.QueryEscape(id)); code != http.StatusOK || body != "{\"messages\":[]}\n" {
			t.Errorf("read socket messages of %s: %d %q", id, code, body)
		}
	}
	search, err := idx.messages(ctx, "", "older "+sendOnlyJID, "", 50)
	if err != nil || len(search.Messages) != 0 {
		t.Errorf("search returned ruled rows: %+v, %v", search.Messages, err)
	}
	changes, err := idx.changes(ctx, 0, 100)
	if err != nil {
		t.Fatal(err)
	}
	for _, c := range changes.Changes {
		if c.Message.ChatID == ruleJID || c.Message.ChatID == sendOnlyJID {
			t.Errorf("changes returned a ruled row: %+v", c.Message)
		}
	}
	chats := readChats(t, r, "")
	if findChat(chats, ruleJID) != nil {
		t.Error("a hidden chat was listed")
	}
	if findChat(chats, sendOnlyJID) == nil {
		t.Error("a send-only chat must stay listed")
	}

	// One page of two: the ruled rows sort first among the newest, so a filter after the query would leave the page empty.
	page, err := idx.messages(ctx, "", "", "", 2)
	if err != nil || len(page.Messages) != 2 || page.Next == "" {
		t.Fatalf("page = %+v, %v; want two visible rows and a cursor", page, err)
	}
	for _, m := range page.Messages {
		if m.ChatID == ruleJID || m.ChatID == sendOnlyJID {
			t.Errorf("page returned a ruled row: %+v", m)
		}
	}
}
