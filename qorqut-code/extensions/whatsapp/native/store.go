package main

import (
	"context"
	"database/sql"
	"encoding/base64"
	"encoding/json"
	"errors"
	"net/url"
	"slices"
	"strings"
	"time"

	_ "github.com/mattn/go-sqlite3"
	"go.mau.fi/whatsmeow/types"
)

type message struct {
	ChatID     string `json:"chat_id"`
	ID         string `json:"id"`
	Sender     string `json:"sender"`
	SenderName string `json:"sender_name"`
	FromMe     bool   `json:"from_me"`
	SentAt     int64  `json:"sent_at"` // Unix seconds
	Kind       string `json:"kind"`
	Text       string `json:"text"`
	State      string `json:"state"`
	Edited     bool   `json:"edited"`
	Source     string `json:"source"`
	version    int64  // Unix milliseconds of this content
	media      *mediaDetails
}

// fields matches messageColumns.
func (m *message) fields() []any {
	return []any{&m.ChatID, &m.ID, &m.Sender, &m.SenderName, &m.FromMe, &m.SentAt, &m.Kind, &m.Text, &m.State, &m.Edited, &m.Source}
}

const messageColumns = "m.chat_id,m.id,m.sender,m.sender_name,m.from_me,m.sent_at,m.kind,m.text,m.state,m.edited,m.source"

type index struct {
	db      *sql.DB
	privacy *privacy
	// chatMode, when set, also resolves a chat through its other IDs.
	chatMode func(context.Context, string) string
}

func (s *index) modeOf(ctx context.Context, id string) string {
	if s.chatMode != nil {
		return s.chatMode(ctx, id)
	}
	return s.privacy.lookup(id)
}

func sqliteURL(path string) string {
	return (&url.URL{Scheme: "file", Path: path, RawQuery: "_foreign_keys=on&_busy_timeout=5000&_journal_mode=WAL&_secure_delete=on"}).String()
}

const indexSchema = `
CREATE TABLE IF NOT EXISTS metadata (key TEXT PRIMARY KEY, value TEXT NOT NULL);
CREATE TABLE IF NOT EXISTS chats (id TEXT PRIMARY KEY, name TEXT NOT NULL DEFAULT '');
CREATE TABLE IF NOT EXISTS messages (chat_id TEXT NOT NULL, id TEXT NOT NULL, sender TEXT NOT NULL,
 sender_name TEXT NOT NULL, from_me INTEGER NOT NULL, sent_at INTEGER NOT NULL, kind TEXT NOT NULL,
 text TEXT NOT NULL, state TEXT NOT NULL, edited INTEGER NOT NULL, source TEXT NOT NULL,
 version INTEGER NOT NULL, PRIMARY KEY(chat_id,id));
CREATE INDEX IF NOT EXISTS messages_time ON messages(sent_at DESC,chat_id DESC,id DESC);
CREATE TABLE IF NOT EXISTS changes (cursor INTEGER PRIMARY KEY AUTOINCREMENT, chat_id TEXT NOT NULL,
 message_id TEXT NOT NULL, recorded_at INTEGER NOT NULL);
CREATE TABLE IF NOT EXISTS media (chat_id TEXT NOT NULL, message_id TEXT NOT NULL, kind TEXT NOT NULL,
 mime_type TEXT NOT NULL, file_length INTEGER NOT NULL, file_name TEXT NOT NULL, voice INTEGER NOT NULL,
 seconds INTEGER NOT NULL, media_type TEXT NOT NULL, direct_path TEXT NOT NULL, media_key BLOB NOT NULL,
 file_enc_sha256 BLOB NOT NULL, file_sha256 BLOB NOT NULL, PRIMARY KEY(chat_id,message_id));
CREATE TABLE IF NOT EXISTS send_requests (request_id TEXT PRIMARY KEY, fingerprint TEXT NOT NULL,
 chat_id TEXT NOT NULL, message_id TEXT NOT NULL UNIQUE, state TEXT NOT NULL, sender TEXT NOT NULL,
 created_at INTEGER NOT NULL, sent_at INTEGER NOT NULL DEFAULT 0);
`

func openIndex(path string) (*index, error) {
	db, err := sql.Open("sqlite3", sqliteURL(path))
	if err != nil {
		return nil, err
	}
	db.SetMaxOpenConns(1) // no query can run while rows are open
	if _, err = db.Exec(indexSchema); err != nil {
		db.Close()
		return nil, err
	}
	return &index{db: db, privacy: &privacy{}}, nil
}

func (s *index) exec(ctx context.Context, statement string, args ...any) error {
	_, err := s.db.ExecContext(ctx, statement, args...)
	return err
}

func (s *index) meta(ctx context.Context, key string) (value string, err error) {
	err = s.db.QueryRowContext(ctx, "SELECT value FROM metadata WHERE key=?", key).Scan(&value)
	return
}

func (s *index) stored(ctx context.Context, chat, id string) (found bool, err error) {
	err = s.db.QueryRowContext(ctx, "SELECT EXISTS(SELECT 1 FROM messages WHERE chat_id=? AND id=?)", chat, id).Scan(&found)
	return
}

// scanRows returns what it read along with any error; whole is false when the query or a scan failed.
func scanRows[T any](ctx context.Context, db *sql.DB, statement string, scan func(*sql.Rows, *T) error, args ...any) (list []T, whole bool, err error) {
	list = []T{}
	rows, err := db.QueryContext(ctx, statement, args...)
	if err != nil {
		return list, false, err
	}
	defer rows.Close()
	for rows.Next() {
		var item T
		if err = scan(rows, &item); err != nil {
			return list, false, err
		}
		list = append(list, item)
	}
	return list, true, rows.Err()
}

type sqlFilter struct {
	terms []string
	args  []any
}

func (f *sqlFilter) and(term string, args ...any) {
	f.terms, f.args = append(f.terms, "("+term+")"), append(f.args, args...)
}

func (f *sqlFilter) andIf(term, value string) {
	if value != "" {
		f.and(term, value)
	}
}

func (f *sqlFilter) String() string {
	if len(f.terms) == 0 {
		return "1"
	}
	return strings.Join(f.terms, " AND ")
}

// placeholders needs at least one ID.
func placeholders(ids []string) (string, []any) {
	args := make([]any, len(ids))
	for i, id := range ids {
		args[i] = id
	}
	return "(?" + strings.Repeat(",?", len(ids)-1) + ")", args
}

func (s *index) bindAccount(ctx context.Context, id string) error {
	if id == "" {
		return errors.New("account is not linked")
	}
	if err := s.exec(ctx, "INSERT OR IGNORE INTO metadata(key,value) VALUES('account',?)", id); err != nil {
		return err
	}
	bound, err := s.meta(ctx, "account")
	if err == nil && bound != id {
		err = errors.New("this data directory belongs to another WhatsApp account; use a new private directory")
	}
	return err
}

func (s *index) nameChat(ctx context.Context, id, name string) error {
	return s.exec(ctx, "INSERT INTO chats(id,name) VALUES(?,?) ON CONFLICT(id) DO UPDATE SET name=excluded.name WHERE excluded.name<>''", id, name)
}

// renameChat never creates a row: the address book must not become empty conversations.
func (s *index) renameChat(ctx context.Context, id, name string) error {
	if name == "" {
		return nil
	}
	return s.exec(ctx, "UPDATE chats SET name=? WHERE id=? AND name<>?", name, id, name)
}

// chatListed decides what may be sent to; only WhatsApp's chat list and stored messages create rows.
func (s *index) chatListed(ctx context.Context, id string) (listed bool, err error) {
	if s.modeOf(ctx, id) != modeHidden {
		err = s.db.QueryRowContext(ctx, "SELECT EXISTS(SELECT 1 FROM chats WHERE id=?)", id).Scan(&listed)
	}
	return
}

func (s *index) put(ctx context.Context, m message) error {
	if m.ID == "" || m.ChatID == "" {
		return errors.New("message has no identity")
	}
	tx, err := s.db.BeginTx(ctx, nil)
	if err != nil {
		return err
	}
	defer tx.Rollback()
	if _, err = tx.ExecContext(ctx, "INSERT OR IGNORE INTO chats(id) VALUES(?)", m.ChatID); err != nil {
		return err
	}
	// Deleted is final; omitted can only become deleted. An edit keeps the message's time, and history
	// does not override a live copy of the same version.
	result, err := tx.ExecContext(ctx, `INSERT INTO messages
 (chat_id,id,sender,sender_name,from_me,sent_at,kind,text,state,edited,source,version)
 VALUES(?,?,?,?,?,?,?,?,?,?,?,?) ON CONFLICT(chat_id,id) DO UPDATE SET kind=excluded.kind,text=excluded.text,
 state=excluded.state,edited=excluded.edited,source=excluded.source,version=excluded.version
 WHERE messages.state<>'deleted' AND (excluded.state IN ('deleted','omitted') AND messages.state<>excluded.state
 OR messages.state<>'omitted' AND excluded.version>=messages.version
 AND NOT (messages.source='live' AND excluded.source='history' AND excluded.version=messages.version)
 AND (messages.text,messages.kind,messages.state,messages.edited)<>(excluded.text,excluded.kind,excluded.state,excluded.edited))`,
		append(m.fields(), m.version)...)
	if err != nil {
		return err
	}
	n, err := result.RowsAffected()
	if err != nil {
		return err
	}
	if n > 0 {
		_, err = tx.ExecContext(ctx, "INSERT INTO changes(chat_id,message_id,recorded_at) VALUES(?,?,?)", m.ChatID, m.ID, time.Now().Unix())
	} else {
		// The same content may still turn history into live or advance the version, with no change record.
		_, err = tx.ExecContext(ctx, `UPDATE messages SET source=CASE WHEN ?='live' THEN 'live' ELSE source END,
 version=MAX(version,?) WHERE chat_id=? AND id=? AND state='active' AND (state,kind,text,edited)=(?,?,?,?)`,
			m.Source, m.version, m.ChatID, m.ID, m.State, m.Kind, m.Text, m.Edited)
	}
	if err == nil {
		err = putMedia(ctx, tx, m)
	}
	if err != nil {
		return err
	}
	return tx.Commit()
}

// The cursors are part of the read protocol; the host builds pageKey ones itself.
type pageKey struct {
	Time int64
	Chat string
	ID   string
}

type chatKey struct {
	Activity int64
	ID       string
}

func unpackCursor(cursor string, key any) bool {
	body, err := base64.RawURLEncoding.DecodeString(cursor)
	return err == nil && json.Unmarshal(body, key) == nil
}

func parseBefore(cursor string) (key pageKey, err error) {
	if !unpackCursor(cursor, &key) || key.ID == "" || key.Chat == "" {
		err = errors.New("invalid before cursor")
	}
	return
}

func parseAfter(cursor string) (key chatKey, err error) {
	if !unpackCursor(cursor, &key) || key.ID == "" {
		err = errors.New("invalid after cursor")
	}
	return
}

func cutPage[T any](list []T, limit int, key func(T) any) ([]T, string) {
	if len(list) <= limit {
		return list, ""
	}
	body, _ := json.Marshal(key(list[limit-1]))
	return list[:limit], base64.RawURLEncoding.EncodeToString(body)
}

type messagePage struct {
	Messages []message `json:"messages"`
	Next     string    `json:"next_before,omitempty"`
}

func (s *index) messages(ctx context.Context, chat, query, before string, limit int) (page messagePage, err error) {
	page.Messages = []message{}
	var where sqlFilter
	// Excluded in the query, so page sizes and cursors count readable rows only.
	s.privacy.exclude(&where, "m.chat_id", modeHidden, modeSendOnly)
	where.andIf("m.chat_id=?", chat)
	where.andIf("instr(lower(m.text),lower(?))>0", query)
	if before != "" {
		key, err := parseBefore(before)
		if err != nil {
			return page, err
		}
		where.and("(m.sent_at,m.chat_id,m.id)<(?,?,?)", key.Time, key.Chat, key.ID)
	}
	list, _, err := scanRows(ctx, s.db, "SELECT "+messageColumns+" FROM messages m WHERE "+where.String()+" ORDER BY m.sent_at DESC,m.chat_id DESC,m.id DESC LIMIT ?",
		func(rows *sql.Rows, m *message) error { return rows.Scan(m.fields()...) }, append(where.args, limit+1)...)
	page.Messages, page.Next = cutPage(list, limit, func(m message) any { return pageKey{m.SentAt, m.ChatID, m.ID} })
	return page, err
}

type chat struct {
	ID       string   `json:"id"`
	Name     string   `json:"name"`
	LastAt   int64    `json:"last_message_at"`
	Aliases  []string `json:"aliases"`
	SendOnly bool     `json:"send_only,omitempty"`
	IsGroup  bool     `json:"is_group"`
}

type chatPage struct {
	Chats []chat `json:"chats"`
	Next  string `json:"next_after,omitempty"`
}

func (s *index) chats(ctx context.Context, query, after string, since int64, limit int) (page chatPage, err error) {
	page.Chats = []chat{}
	var joined, where, having sqlFilter
	joined.and("m.chat_id=c.id")
	// A send-only chat is listed, but with no message time.
	s.privacy.exclude(&joined, "m.chat_id", modeHidden, modeSendOnly)
	where.and("instr(lower(c.name),lower(?))>0 OR instr(c.id,?)>0", query, query)
	s.privacy.exclude(&where, "c.id", modeHidden)
	if after != "" {
		key, err := parseAfter(after)
		if err != nil {
			return page, err
		}
		having.and("(last,c.id)<(?,?)", key.Activity, key.ID)
	}
	if since > 0 {
		having.and("last>=?", since)
	}
	list, _, err := scanRows(ctx, s.db, "SELECT c.id,c.name,COALESCE(MAX(m.sent_at),0) AS last FROM chats c LEFT JOIN messages m ON "+
		joined.String()+" WHERE "+where.String()+" GROUP BY c.id HAVING "+having.String()+" ORDER BY last DESC,c.id DESC LIMIT ?",
		func(rows *sql.Rows, c *chat) error {
			c.Aliases = []string{}
			err := rows.Scan(&c.ID, &c.Name, &c.LastAt)
			c.IsGroup = strings.HasSuffix(c.ID, "@"+types.GroupServer)
			return err
		}, slices.Concat(joined.args, where.args, having.args, []any{limit + 1})...)
	page.Chats, page.Next = cutPage(list, limit, func(c chat) any { return chatKey{c.LastAt, c.ID} })
	return page, err
}

type change struct {
	Cursor     int64   `json:"cursor"`
	RecordedAt int64   `json:"recorded_at"`
	Message    message `json:"message"` // current state, so deleted text is not retained
}

type changePage struct {
	Changes []change `json:"changes"`
	Next    int64    `json:"next_after"`
	HasMore bool     `json:"has_more"`
}

func (s *index) changes(ctx context.Context, after int64, limit int) (page changePage, err error) {
	page = changePage{Changes: []change{}, Next: after}
	var where sqlFilter
	where.and("c.cursor>?", after)
	s.privacy.exclude(&where, "c.chat_id", modeHidden, modeSendOnly)
	list, whole, err := scanRows(ctx, s.db, "SELECT c.cursor,c.recorded_at,"+messageColumns+
		" FROM changes c JOIN messages m ON m.chat_id=c.chat_id AND m.id=c.message_id WHERE "+where.String()+" ORDER BY c.cursor LIMIT ?",
		func(rows *sql.Rows, c *change) error {
			return rows.Scan(append([]any{&c.Cursor, &c.RecordedAt}, c.Message.fields()...)...)
		}, append(where.args, limit+1)...)
	page.Changes = list
	if !whole {
		return page, err // the cursor stays at after
	}
	if page.HasMore = len(list) > limit; page.HasMore {
		page.Changes = list[:limit]
	}
	if n := len(page.Changes); n > 0 {
		page.Next = page.Changes[n-1].Cursor
	}
	return page, err
}

// purge deletes what is stored of the chats, keeps send receipts and truncates the write-ahead log.
func (s *index) purge(ctx context.Context, ids []string, deleteChats bool) error {
	if len(ids) == 0 {
		return nil
	}
	list, args := placeholders(ids)
	tables := []string{"messages WHERE chat_id", "changes WHERE chat_id", "media WHERE chat_id"}
	if deleteChats {
		tables = append(tables, "chats WHERE id")
	}
	tx, err := s.db.BeginTx(ctx, nil)
	if err != nil {
		return err
	}
	defer tx.Rollback()
	for _, table := range tables {
		if _, err = tx.ExecContext(ctx, "DELETE FROM "+table+" IN "+list, args...); err != nil {
			return err
		}
	}
	if err = tx.Commit(); err != nil {
		return err
	}
	return s.exec(ctx, "PRAGMA wal_checkpoint(TRUNCATE)")
}
