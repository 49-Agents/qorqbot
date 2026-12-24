package main

import (
	"context"
	"encoding/base64"
	"encoding/json"
	"errors"
	"fmt"
	"net/http"
	"reflect"
	"strings"
	"testing"

	"go.mau.fi/whatsmeow/types"
	"go.mau.fi/whatsmeow/types/events"
)

// storeChatAt writes one ordinary message, so a chat gets that last_message_at and a chat row.
func storeChatAt(t *testing.T, idx *index, chat, id string, sentAt int64) {
	t.Helper()
	m := message{ChatID: chat, ID: id, Sender: chat, Kind: "text", Text: "message " + id, State: "active",
		Source: "live", SentAt: sentAt, version: sentAt * 1000}
	if err := idx.put(context.Background(), m); err != nil {
		t.Fatal(err)
	}
}

// storeIncoming writes one message of a named sender, the only thing a group fallback name is built from.
func storeIncoming(t *testing.T, idx *index, chat, id, sender, senderName string, sentAt int64) {
	t.Helper()
	m := message{ChatID: chat, ID: id, Sender: sender, SenderName: senderName, Kind: "text", Text: "message " + id,
		State: "active", Source: "live", SentAt: sentAt, version: sentAt * 1000}
	if err := idx.put(context.Background(), m); err != nil {
		t.Fatal(err)
	}
}

func chatIDs(page chatPage) []string {
	ids := make([]string, 0, len(page.Chats))
	for _, c := range page.Chats {
		ids = append(ids, c.ID)
	}
	return ids
}

func equalIDs(got, want []string) bool {
	if len(got) != len(want) {
		return false
	}
	for i := range got {
		if got[i] != want[i] {
			return false
		}
	}
	return true
}

func TestChatsNewestFirstWithIdTies(t *testing.T) {
	idx := testIndex(t)
	ctx := context.Background()
	// Two chats share the newest time, so the higher id comes first; a chat with no messages is last.
	storeChatAt(t, idx, "15550000021@s.whatsapp.net", "A", 100)
	storeChatAt(t, idx, "15550000022@s.whatsapp.net", "B", 100)
	storeChatAt(t, idx, "15550000023@s.whatsapp.net", "C", 50)
	page, err := idx.chats(ctx, "", "", 0, 100)
	if err != nil {
		t.Fatal(err)
	}
	want := []string{"15550000022@s.whatsapp.net", "15550000021@s.whatsapp.net", "15550000023@s.whatsapp.net",
		chatWithMessage, chatNoMessages}
	if !equalIDs(chatIDs(page), want) {
		t.Errorf("chats = %v; want %v", chatIDs(page), want)
	}
	if page.Next != "" {
		t.Errorf("a page that fits must carry no cursor: %q", page.Next)
	}
}

func TestChatsCursorPagesEveryChatOnce(t *testing.T) {
	idx := testIndex(t)
	ctx := context.Background()
	for i, sentAt := range []int64{100, 100, 90, 80, 80, 70, 0} {
		storeChatAt(t, idx, fmt.Sprintf("155500001%02d@s.whatsapp.net", i), fmt.Sprintf("M%d", i), sentAt)
	}
	all, err := idx.chats(ctx, "", "", 0, 100)
	if err != nil {
		t.Fatal(err)
	}
	if len(all.Chats) != 9 {
		t.Fatalf("all chats = %v; want 9", chatIDs(all))
	}
	seen := []string{}
	after := ""
	for pages := 0; ; pages++ {
		page, err := idx.chats(ctx, "", after, 0, 3)
		if err != nil {
			t.Fatal(err)
		}
		if len(page.Chats) > 3 {
			t.Fatalf("page of %d chats over a limit of 3", len(page.Chats))
		}
		seen = append(seen, chatIDs(page)...)
		if page.Next == "" {
			break
		}
		if pages > 20 {
			t.Fatal("paging does not end")
		}
		after = page.Next
	}
	if !equalIDs(seen, chatIDs(all)) {
		t.Errorf("paged chats = %v; want %v", seen, chatIDs(all))
	}
}

func TestChatsSinceBound(t *testing.T) {
	idx := testIndex(t)
	ctx := context.Background()
	storeChatAt(t, idx, "15550000021@s.whatsapp.net", "A", 100)
	if page, err := idx.chats(ctx, "", "", 100, 100); err != nil || !equalIDs(chatIDs(page), []string{"15550000021@s.whatsapp.net"}) {
		t.Errorf("the bound includes the chat at exactly since: %v, %v", chatIDs(page), err)
	}
	if page, err := idx.chats(ctx, "", "", 101, 100); err != nil || len(page.Chats) != 0 {
		t.Errorf("newer than the newest chat: %v, %v", chatIDs(page), err)
	}
	if page, err := idx.chats(ctx, "", "", 0, 100); err != nil || len(page.Chats) != 3 {
		t.Errorf("since 0 keeps every chat: %v, %v", chatIDs(page), err)
	}
	// The query filter still composes with the bound.
	if page, err := idx.chats(ctx, "15550000021", "", 100, 100); err != nil || !equalIDs(chatIDs(page), []string{"15550000021@s.whatsapp.net"}) {
		t.Errorf("query with since: %v, %v", chatIDs(page), err)
	}
	if page, err := idx.chats(ctx, "120363", "", 100, 100); err != nil || len(page.Chats) != 0 {
		t.Errorf("a bound excludes the matching chat without messages: %v, %v", chatIDs(page), err)
	}
}

func TestPrivacyExcludedFromOrderedChatPage(t *testing.T) {
	idx := testIndex(t)
	ctx := context.Background()
	storeChatAt(t, idx, ruleJID, "HID", 1000)   // newest of all
	storeChatAt(t, idx, sendOnlyJID, "SO", 900) // second newest
	storeChatAt(t, idx, "15550000021@s.whatsapp.net", "V", 800)
	// No purge: the rows are there and only the query keeps them out of the page.
	idx.privacy.set([]privacyRule{{ChatID: ruleJID, Mode: modeHidden}, {ChatID: sendOnlyJID, Mode: modeSendOnly}},
		map[string]string{ruleJID: modeHidden, sendOnlyJID: modeSendOnly})
	// The send-only chat is listed at no activity of its own, and the hidden chat at none at all: neither its message
	// time may count, so a bound just under either leaves the page empty.
	for _, c := range []struct {
		since int64
		want  []string
	}{
		{0, []string{"15550000021@s.whatsapp.net", chatWithMessage, sendOnlyJID, chatNoMessages}},
		{800, []string{"15550000021@s.whatsapp.net"}},
		{900, nil},
		{1000, nil},
	} {
		page, err := idx.chats(ctx, "", "", c.since, 100)
		if err != nil {
			t.Fatal(err)
		}
		if !equalIDs(chatIDs(page), c.want) {
			t.Errorf("since %d: chats = %v; want %v", c.since, chatIDs(page), c.want)
		}
	}
}

func TestReadSocketSinceAndCursor(t *testing.T) {
	idx := testIndex(t)
	ctx := context.Background()
	storeChatAt(t, idx, "15550000021@s.whatsapp.net", "A", 100)
	storeChatAt(t, idx, "15550000022@s.whatsapp.net", "B", 50)
	r := &receiver{ctx: ctx, index: idx}

	code, body := readBody(t, r, "/chats?since=100")
	if code != http.StatusOK || !strings.Contains(body, "15550000021@s.whatsapp.net") || strings.Contains(body, "15550000022@s.whatsapp.net") {
		t.Errorf("since as seconds: %d %s", code, body)
	}
	code, body = readBody(t, r, "/chats?since=1970-01-01T00:01:40Z")
	if code != http.StatusOK || !strings.Contains(body, "15550000021@s.whatsapp.net") || strings.Contains(body, "15550000022@s.whatsapp.net") {
		t.Errorf("since as a time: %d %s", code, body)
	}
	for _, target := range []string{
		"/chats?since=bogus",
		"/chats?since=-1",
		"/chats?since=2026-12-12",
		"/chats?since=1.5",
		"/chats?after_chat=bogus",
		"/messages?chat_id=" + urlQuery(chatWithMessage) + "&since=1",
		"/changes?since=1",
	} {
		if code, body := readBody(t, r, target); code != http.StatusBadRequest || !strings.Contains(body, "invalid read query") {
			t.Errorf("%s: %d %q; want the invalid read query refusal", target, code, body)
		}
	}
	// The cursor the same socket returned is accepted and continues the list.
	code, body = readBody(t, r, "/chats?limit=2")
	if code != http.StatusOK {
		t.Fatalf("first page: %d %s", code, body)
	}
	var first chatPage
	if err := json.Unmarshal([]byte(body), &first); err != nil || first.Next == "" {
		t.Fatalf("first page cursor: %q, %v", first.Next, err)
	}
	if len(first.Chats) != 2 {
		t.Fatalf("first page = %v", chatIDs(first))
	}
	code, body = readBody(t, r, "/chats?limit=2&after_chat="+first.Next)
	var second chatPage
	if err := json.Unmarshal([]byte(body), &second); err != nil || code != http.StatusOK {
		t.Fatalf("second page: %d %s", code, body)
	}
	for _, c := range second.Chats {
		for _, seen := range first.Chats {
			if c.ID == seen.ID {
				t.Errorf("chat %s appears on both pages", c.ID)
			}
		}
	}
}

func urlQuery(value string) string {
	return strings.ReplaceAll(value, "@", "%40")
}

func TestReadInputSince(t *testing.T) {
	cases := []struct {
		name string
		in   readInput
		ok   bool
	}{
		{"unix seconds as a number", readInput{Action: "chats", Since: float64(1797044400)}, true},
		{"unix seconds as text", readInput{Action: "chats", Since: "1797044400"}, true},
		{"zero", readInput{Action: "chats", Since: float64(0)}, true},
		{"rfc3339", readInput{Action: "chats", Since: "2026-12-12T05:00:00+02:00"}, true},
		{"fractional", readInput{Action: "chats", Since: "2026-12-12T03:00:00.250Z"}, true},
		{"no offset", readInput{Action: "chats", Since: "2026-12-12T03:00:00"}, false},
		{"date alone", readInput{Action: "chats", Since: "2026-12-12"}, false},
		{"words", readInput{Action: "chats", Since: "yesterday"}, false},
		{"empty text", readInput{Action: "chats", Since: ""}, false},
		{"negative", readInput{Action: "chats", Since: float64(-1)}, false},
		{"fraction", readInput{Action: "chats", Since: 1.5}, false},
		{"bool", readInput{Action: "chats", Since: true}, false},
		{"list", readInput{Action: "chats", Since: []any{"2026-12-12T03:00:00Z"}}, false},
		{"not on chats", readInput{Action: "status", Since: float64(1)}, false},
	}
	for _, c := range cases {
		err := c.in.validate()
		if (err == nil) != c.ok {
			t.Errorf("%s: err = %v; want ok=%v", c.name, err, c.ok)
		}
	}
	for value, want := range map[string]int64{
		"1797044400":                1797044400,
		"2026-12-12T03:00:00Z":      1797044400,
		"2026-12-12T05:00:00+02:00": 1797044400,
		"2026-12-11T22:00:00-05:00": 1797044400,
		"2026-12-12T03:00:00.250Z":  1797044400,
	} {
		in := readInput{Action: "chats", Since: value}
		if seconds, err := in.sinceSeconds(); err != nil || seconds != want {
			t.Errorf("sinceSeconds(%q) = %d, %v; want %d", value, seconds, err, want)
		}
	}
	in := readInput{Action: "chats", Since: float64(1797044400)}
	if seconds, err := in.sinceSeconds(); err != nil || seconds != 1797044400 {
		t.Errorf("sinceSeconds(number) = %d, %v", seconds, err)
	}
}

func TestReadInputAfterChatCursor(t *testing.T) {
	cursor := base64.RawURLEncoding.EncodeToString([]byte(`{"Activity":1700000000,"ID":"15550000001@s.whatsapp.net"}`))
	if err := (&readInput{Action: "chats", AfterChat: cursor}).validate(); err != nil {
		t.Errorf("the connector's own cursor must be accepted: %v", err)
	}
	for name, value := range map[string]string{
		"not base64":  "not-a-cursor",
		"padded":      cursor + "==",
		"not json":    base64.RawURLEncoding.EncodeToString([]byte("nonsense")),
		"no id":       base64.RawURLEncoding.EncodeToString([]byte(`{"Activity":1}`)),
		"plain chat":  chatWithMessage,
		"over bounds": strings.Repeat("a", 1025),
	} {
		if err := (&readInput{Action: "chats", AfterChat: value}).validate(); err == nil {
			t.Errorf("%s must be refused", name)
		}
	}
}

// The tool decodes its arguments from JSON, so both forms of since must arrive intact.
func TestReadInputDecodesSince(t *testing.T) {
	for _, body := range []string{`{"action":"chats","since":1797044400}`, `{"action":"chats","since":"2026-12-12T03:00:00Z"}`} {
		var in readInput
		if err := json.Unmarshal([]byte(body), &in); err != nil {
			t.Fatalf("%s: %v", body, err)
		}
		if err := in.validate(); err != nil {
			t.Errorf("%s: %v", body, err)
			continue
		}
		if seconds, err := in.sinceSeconds(); err != nil || seconds != 1797044400 {
			t.Errorf("%s: since = %d, %v", body, seconds, err)
		}
	}
	// The schema the tool publishes is generated from readInput; a type it cannot describe would panic here.
	if newMCPServer("/tmp/unused-whatsapp.sock", true) == nil {
		t.Fatal("the read tool server was not built")
	}
}

func TestReadToolTexts(t *testing.T) {
	sentence := " Chats are listed newest activity first; since (Unix seconds, or an ISO-8601 time with offset) keeps only chats whose last message is at or after it."
	if !strings.Contains(readToolDescription, "Reading does not acknowledge WhatsApp messages."+sentence+" This tool never sends") {
		t.Errorf("the description is not the text the host repeats: %q", readToolDescription)
	}
	field, ok := reflect.TypeOf(readInput{}).FieldByName("Since")
	if !ok {
		t.Fatal("readInput has no since argument")
	}
	if got := field.Tag.Get("jsonschema"); got != "For chats: only chats whose last message is at or after this time, as Unix seconds or an ISO-8601 time with offset." {
		t.Errorf("since description = %q", got)
	}
	field, ok = reflect.TypeOf(readInput{}).FieldByName("AfterChat")
	if !ok {
		t.Fatal("readInput has no after_chat argument")
	}
	if got := field.Tag.Get("jsonschema"); got != "next_after from chats, keeping the same query and since." {
		t.Errorf("after_chat description = %q", got)
	}
}

// fakeGroupLister is the one call the subject backfill makes on the WhatsApp client.
type fakeGroupLister struct {
	groups []*types.GroupInfo
	err    error
	calls  int
}

func (f *fakeGroupLister) GetJoinedGroups(context.Context) ([]*types.GroupInfo, error) {
	f.calls++
	return f.groups, f.err
}

func TestGroupSubjectFromEvents(t *testing.T) {
	idx := testIndex(t)
	ctx := context.Background()
	r := &receiver{ctx: ctx, index: idx, client: storeClient(t, fakeLIDStore{})}
	group := "1203630000000041@g.us"
	r.event(&events.GroupInfo{JID: jidOf(t, group), Name: &types.GroupName{Name: "Roadmap"}})
	if n := countRows(t, idx, "SELECT COUNT(*) FROM chats WHERE id=? AND name='Roadmap'", group); n != 1 {
		t.Errorf("a group name change must be stored: %d rows", n)
	}
	joined := "1203630000000042@g.us"
	r.event(&events.JoinedGroup{GroupInfo: types.GroupInfo{JID: jidOf(t, joined), GroupName: types.GroupName{Name: "Hikers"}}})
	if n := countRows(t, idx, "SELECT COUNT(*) FROM chats WHERE id=? AND name='Hikers'", joined); n != 1 {
		t.Errorf("a joined group's subject must be stored: %d rows", n)
	}
	// A hidden group gets no row at all, not even its subject.
	hidden := "1203630000000043@g.us"
	idx.privacy.set([]privacyRule{{ChatID: hidden, Mode: modeHidden}}, map[string]string{hidden: modeHidden})
	r.event(&events.GroupInfo{JID: jidOf(t, hidden), Name: &types.GroupName{Name: "Secret"}})
	if n := countRows(t, idx, "SELECT COUNT(*) FROM chats WHERE id=?", hidden); n != 0 {
		t.Errorf("a hidden group must have no row: %d", n)
	}
}

func TestGroupNamesBackfill(t *testing.T) {
	idx := testIndex(t)
	ctx := context.Background()
	hidden := "1203630000000043@g.us"
	idx.privacy.set([]privacyRule{{ChatID: hidden, Mode: modeHidden}}, map[string]string{hidden: modeHidden})
	lister := &fakeGroupLister{groups: []*types.GroupInfo{
		{JID: jidOf(t, "1203630000000044@g.us"), GroupName: types.GroupName{Name: "Book club"}},
		{JID: jidOf(t, hidden), GroupName: types.GroupName{Name: "Secret"}},
	}}
	r := &receiver{ctx: ctx, index: idx, client: storeClient(t, fakeLIDStore{}), groups: lister}
	r.event(&events.Connected{})
	if lister.calls != 1 {
		t.Fatalf("the backfill must list once: %d calls", lister.calls)
	}
	if n := countRows(t, idx, "SELECT COUNT(*) FROM chats WHERE id=? AND name='Book club'", "1203630000000044@g.us"); n != 1 {
		t.Errorf("a joined group's subject must be stored: %d rows", n)
	}
	if n := countRows(t, idx, "SELECT COUNT(*) FROM chats WHERE id=?", hidden); n != 0 {
		t.Errorf("the backfill must not create a row for a hidden group: %d", n)
	}
	// Once stored, a second connect does not list again.
	r.event(&events.Connected{})
	if lister.calls != 1 {
		t.Errorf("the backfill ran again after it succeeded: %d calls", lister.calls)
	}

	// A listing that fails counts in the chat_store stage and is tried again only at the next connect.
	down := &fakeGroupLister{err: errors.New("offline")}
	second := testIndex(t)
	other := &receiver{ctx: ctx, index: second, client: storeClient(t, fakeLIDStore{}), groups: down}
	other.event(&events.Connected{})
	if got := other.errorsByStage[chatStore].Load(); got != 1 {
		t.Errorf("a failed listing must count in the chat_store stage: %d", got)
	}
	down.err = nil
	down.groups = []*types.GroupInfo{{JID: jidOf(t, "1203630000000045@g.us"), GroupName: types.GroupName{Name: "Recovered"}}}
	other.event(&events.Connected{})
	if down.calls != 2 {
		t.Errorf("a failed listing must be retried at the next connect: %d calls", down.calls)
	}
	if n := countRows(t, second, "SELECT COUNT(*) FROM chats WHERE id=? AND name='Recovered'", "1203630000000045@g.us"); n != 1 {
		t.Errorf("the retried listing must store the subject: %d rows", n)
	}
}

func TestGroupFallbackName(t *testing.T) {
	idx := testIndex(t)
	ctx := context.Background()
	group := "1203630000000046@g.us"
	if err := idx.nameChat(ctx, group, ""); err != nil {
		t.Fatal(err)
	}
	r := &receiver{ctx: ctx, index: idx}
	// A group with no subject and nothing stored is named "Group".
	c := findChat(readChats(t, r, ""), group)
	if c == nil || c["name"] != "Group" || c["is_group"] != true {
		t.Fatalf("empty group = %+v", c)
	}
	storeIncoming(t, idx, group, "M1", "15550000002@s.whatsapp.net", "Alice", 10)
	storeIncoming(t, idx, group, "M2", "15550000003@s.whatsapp.net", "Bob", 30)
	storeIncoming(t, idx, group, "M3", "15550000003@s.whatsapp.net", "Bob", 20) // one sender twice
	if c = findChat(readChats(t, r, ""), group); c["name"] != "Group: Bob, Alice" {
		t.Errorf("two senders = %v", c["name"])
	}
	storeIncoming(t, idx, group, "M4", "15550000004@s.whatsapp.net", "Carol", 40)
	storeIncoming(t, idx, group, "M5", "15550000005@s.whatsapp.net", "Dave", 50)
	if c = findChat(readChats(t, r, ""), group); c["name"] != "Group: Dave, Carol, Bob, …" {
		t.Errorf("four senders = %v", c["name"])
	}
	// The fallback is never stored, and the search still matches only stored names.
	if n := countRows(t, idx, "SELECT COUNT(*) FROM chats WHERE id=? AND name='Group: Dave, Carol, Bob, …'", group); n != 0 {
		t.Errorf("the fallback name was stored")
	}
	if c := findChat(readChats(t, r, "Group: Dave"), group); c != nil {
		t.Errorf("a fallback name must not be searchable: %+v", c)
	}
	// A direct chat is not a group.
	if c := findChat(readChats(t, r, ""), chatWithMessage); c == nil || c["is_group"] != false {
		t.Errorf("a direct chat = %+v", c)
	}

	// A send-only group has no readable message, so its fallback names nobody even when a row survived a purge.
	sendOnlyGroup := "1203630000000047@g.us"
	if err := idx.nameChat(ctx, sendOnlyGroup, ""); err != nil {
		t.Fatal(err)
	}
	storeIncoming(t, idx, sendOnlyGroup, "S1", "15550000006@s.whatsapp.net", "Eve", 60)
	idx.privacy.set([]privacyRule{{ChatID: sendOnlyGroup, Mode: modeSendOnly}},
		map[string]string{sendOnlyGroup: modeSendOnly})
	c = findChat(readChats(t, r, ""), sendOnlyGroup)
	if c == nil || c["name"] != "Group" || c["send_only"] != true {
		t.Errorf("a send-only group = %+v", c)
	}
}

func TestChatListedResolvesThroughAlias(t *testing.T) {
	idx := testIndex(t)
	ctx := context.Background()
	ids := fakeLIDStore{}
	r := ruleReceiver(t, idx, storeClient(t, ids), privacyRule{ChatID: ruleJID, Mode: modeHidden})
	idx.chatMode = r.mode
	// WhatsApp listed the chat under its LID before the owner hid it, and the device learns the LID only afterwards.
	if err := idx.nameChat(ctx, ruleLID, "Hidden name"); err != nil {
		t.Fatal(err)
	}
	ids[ruleJID], ids[ruleLID] = ruleLID, ruleJID
	if listed, err := idx.chatListed(ctx, ruleLID); err != nil || listed {
		t.Errorf("a send asked for the LID must be refused like an unknown chat: %v, %v", listed, err)
	}
	if got := r.index.privacy.lookup(ruleLID); got != modeHidden {
		t.Errorf("resolving the rule must expand it: %q", got)
	}
	if out := managedChat(t, idx, ruleLID); out["known"] != false || out["name"] != "" {
		t.Errorf("the managed chat lookup must answer like an unknown chat: %+v", out)
	}
}
