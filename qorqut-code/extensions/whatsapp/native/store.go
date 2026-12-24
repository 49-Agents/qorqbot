package main

import (
	"context"
	"database/sql"
	"encoding/base64"
	"encoding/json"
	"errors"
	"net/url"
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
	SentAt     int64  `json:"sent_at"` // Unix seconds, as reported by WhatsApp.
	Kind       string `json:"kind"`
	Text       string `json:"text"`
	State      string `json:"state"`
	Edited     bool   `json:"edited"`
	Source     string `json:"source"`
	version    int64
	// media holds what is needed to open the file of an image, audio, video or document message. It is never
	// serialized: no read action returns it.
	media *mediaDetails
}

type index struct {
	db *sql.DB
	// privacy is the owner's rule set, shared with the receiver. Every query that returns chats, messages or changes
	// excludes the ids it covers, so a hidden chat's rows are never returned even when one survived a failed purge.
	privacy *privacy
	// chatMode resolves the owner's mode for a chat through every id it is known by; the receiver sets it. A send or a
	// listing asked for an id the expanded set does not hold yet still sees the rule. Nil falls back to the set alone.
	chatMode func(context.Context, string) string
}

// modeOf returns the owner's mode for one chat, through the receiver's resolver when it is set.
func (s *index) modeOf(ctx context.Context, id string) string {
	if s.chatMode != nil {
		return s.chatMode(ctx, id)
	}
	return s.privacy.lookup(id)
}

func sqliteURL(path string) string {
	u := url.URL{Scheme: "file", Path: path}
	u.RawQuery = "_foreign_keys=on&_busy_timeout=5000&_journal_mode=WAL&_secure_delete=on"
	return u.String()
}

func openIndex(path string) (*index, error) {
	db, err := sql.Open("sqlite3", sqliteURL(path))
	if err != nil {
		return nil, err
	}
	db.SetMaxOpenConns(1)
	_, err = db.Exec(`
CREATE TABLE IF NOT EXISTS metadata (key TEXT PRIMARY KEY, value TEXT NOT NULL);
CREATE TABLE IF NOT EXISTS chats (id TEXT PRIMARY KEY, name TEXT NOT NULL DEFAULT '');
CREATE TABLE IF NOT EXISTS messages (
 chat_id TEXT NOT NULL, id TEXT NOT NULL, sender TEXT NOT NULL, sender_name TEXT NOT NULL,
 from_me INTEGER NOT NULL, sent_at INTEGER NOT NULL, kind TEXT NOT NULL, text TEXT NOT NULL,
 state TEXT NOT NULL, edited INTEGER NOT NULL, source TEXT NOT NULL, version INTEGER NOT NULL,
 PRIMARY KEY(chat_id,id));
CREATE INDEX IF NOT EXISTS messages_time ON messages(sent_at DESC,chat_id DESC,id DESC);
CREATE TABLE IF NOT EXISTS changes (
 cursor INTEGER PRIMARY KEY AUTOINCREMENT, chat_id TEXT NOT NULL, message_id TEXT NOT NULL,
 recorded_at INTEGER NOT NULL);
CREATE TABLE IF NOT EXISTS media (
 chat_id TEXT NOT NULL, message_id TEXT NOT NULL, kind TEXT NOT NULL, mime_type TEXT NOT NULL,
 file_length INTEGER NOT NULL, file_name TEXT NOT NULL, voice INTEGER NOT NULL, seconds INTEGER NOT NULL,
 media_type TEXT NOT NULL, direct_path TEXT NOT NULL, media_key BLOB NOT NULL,
 file_enc_sha256 BLOB NOT NULL, file_sha256 BLOB NOT NULL,
 PRIMARY KEY(chat_id,message_id));
CREATE TABLE IF NOT EXISTS send_requests (
 request_id TEXT PRIMARY KEY, fingerprint TEXT NOT NULL, chat_id TEXT NOT NULL,
 message_id TEXT NOT NULL UNIQUE, state TEXT NOT NULL, sender TEXT NOT NULL,
 created_at INTEGER NOT NULL, sent_at INTEGER NOT NULL DEFAULT 0);
`)
	if err != nil {
		db.Close()
		return nil, err
	}
	return &index{db: db, privacy: &privacy{}}, nil
}

func (s *index) bindAccount(ctx context.Context, id string) error {
	if id == "" {
		return errors.New("account is not linked")
	}
	_, err := s.db.ExecContext(ctx, "INSERT OR IGNORE INTO metadata(key,value) VALUES('account',?)", id)
	if err != nil {
		return err
	}
	var existing string
	if err = s.db.QueryRowContext(ctx, "SELECT value FROM metadata WHERE key='account'").Scan(&existing); err != nil {
		return err
	}
	if existing != id {
		return errors.New("this data directory belongs to another WhatsApp account; use a new private directory")
	}
	return nil
}

func (s *index) nameChat(ctx context.Context, id, name string) error {
	_, err := s.db.ExecContext(ctx, `INSERT INTO chats(id,name) VALUES(?,?) ON CONFLICT(id)
 DO UPDATE SET name=excluded.name WHERE excluded.name<>''`, id, name)
	return err
}

// Contact synchronization only renames known chats; it must not turn the
// address book into empty conversations in the message index.
func (s *index) renameChat(ctx context.Context, id, name string) error {
	if name == "" {
		return nil
	}
	_, err := s.db.ExecContext(ctx, "UPDATE chats SET name=? WHERE id=? AND name<>?", name, id, name)
	return err
}

// chatListed is the one rule for a chat that can be sent to: its row exists in chats. Chat rows come only from
// WhatsApp's own conversation list (nameChat) or from a stored message (put); address-book sync never creates one
// (see renameChat). So this holds for every chat that whatsapp_read action chats can return. A hidden chat is never
// listed, so a send to one is refused exactly like a send to an unknown chat.
func (s *index) chatListed(ctx context.Context, id string) (bool, error) {
	if s.modeOf(ctx, id) == modeHidden {
		return false, nil
	}
	var listed bool
	err := s.db.QueryRowContext(ctx, "SELECT EXISTS(SELECT 1 FROM chats WHERE id=?)", id).Scan(&listed)
	return listed, err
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
	// Tombstones cannot be resurrected by delayed history. An edit keeps the
	// original message time; its independent version determines update order.
	result, err := tx.ExecContext(ctx, `INSERT INTO messages
 (chat_id,id,sender,sender_name,from_me,sent_at,kind,text,state,edited,source,version)
 VALUES(?,?,?,?,?,?,?,?,?,?,?,?) ON CONFLICT(chat_id,id) DO UPDATE SET
 kind=excluded.kind,text=excluded.text,state=excluded.state,edited=excluded.edited,
 source=excluded.source,version=excluded.version
 WHERE messages.state<>'deleted' AND
 ((excluded.state IN ('deleted','omitted') AND messages.state<>excluded.state) OR (messages.state<>'omitted' AND excluded.version>=messages.version AND
 NOT (messages.source='live' AND excluded.source='history' AND excluded.version=messages.version) AND
 (messages.text<>excluded.text OR messages.kind<>excluded.kind OR messages.state<>excluded.state
 OR messages.edited<>excluded.edited)))`,
		m.ChatID, m.ID, m.Sender, m.SenderName, m.FromMe, m.SentAt, m.Kind, m.Text,
		m.State, m.Edited, m.Source, m.version)
	if err != nil {
		return err
	}
	n, err := result.RowsAffected()
	if err != nil {
		return err
	}
	if n > 0 {
		_, err = tx.ExecContext(ctx, "INSERT INTO changes(chat_id,message_id,recorded_at) VALUES(?,?,?)", m.ChatID, m.ID, time.Now().Unix())
		if err != nil {
			return err
		}
	} else {
		// A live echo of history promotes the source without producing a second
		// message change. Equal-content newer edits still advance the version.
		_, err = tx.ExecContext(ctx, `UPDATE messages SET source=CASE WHEN ?='live' THEN 'live' ELSE source END,
 version=MAX(version,?) WHERE chat_id=? AND id=? AND state=? AND state='active' AND kind=? AND text=? AND edited=?`,
			m.Source, m.version, m.ChatID, m.ID, m.State, m.Kind, m.Text, m.Edited)
		if err != nil {
			return err
		}
	}
	if err = putMedia(ctx, tx, m); err != nil {
		return err
	}
	return tx.Commit()
}

const messageColumns = "m.chat_id,m.id,m.sender,m.sender_name,m.from_me,m.sent_at,m.kind,m.text,m.state,m.edited,m.source"

func scanMessage(rows interface{ Scan(...any) error }, m *message, prefix ...any) error {
	return rows.Scan(append(prefix, &m.ChatID, &m.ID, &m.Sender, &m.SenderName, &m.FromMe,
		&m.SentAt, &m.Kind, &m.Text, &m.State, &m.Edited, &m.Source)...)
}

type messagePage struct {
	Messages []message `json:"messages"`
	Next     string    `json:"next_before,omitempty"`
}

type pageKey struct {
	Time int64
	Chat string
	ID   string
}

func (s *index) messages(ctx context.Context, chat, query, before string, limit int) (messagePage, error) {
	page := messagePage{Messages: []message{}}
	where, args := []string{"1=1"}, []any{}
	// A hidden or send-only chat never returns a message: the rule is part of the query, so page sizes and cursors
	// count only rows the reader may see.
	if cond, condArgs := s.privacy.excluding("m.chat_id", modeHidden, modeSendOnly); cond != "" {
		where, args = append(where, cond), append(args, condArgs...)
	}
	if chat != "" {
		where, args = append(where, "m.chat_id=?"), append(args, chat)
	}
	if query != "" {
		where, args = append(where, "instr(lower(m.text),lower(?))>0"), append(args, query)
	}
	if before != "" {
		var key pageKey
		body, err := base64.RawURLEncoding.DecodeString(before)
		if err != nil || json.Unmarshal(body, &key) != nil || key.ID == "" || key.Chat == "" {
			return page, errors.New("invalid before cursor")
		}
		where, args = append(where, "(m.sent_at,m.chat_id,m.id)<(?,?,?)"), append(args, key.Time, key.Chat, key.ID)
	}
	args = append(args, limit+1)
	rows, err := s.db.QueryContext(ctx, "SELECT "+messageColumns+" FROM messages m WHERE "+strings.Join(where, " AND ")+" ORDER BY m.sent_at DESC,m.chat_id DESC,m.id DESC LIMIT ?", args...)
	if err != nil {
		return page, err
	}
	defer rows.Close()
	for rows.Next() {
		var m message
		if err = scanMessage(rows, &m); err != nil {
			return page, err
		}
		page.Messages = append(page.Messages, m)
	}
	if len(page.Messages) > limit {
		page.Messages = page.Messages[:limit]
		last := page.Messages[limit-1]
		body, _ := json.Marshal(pageKey{last.SentAt, last.ChatID, last.ID})
		page.Next = base64.RawURLEncoding.EncodeToString(body)
	}
	return page, rows.Err()
}

type chat struct {
	ID     string `json:"id"`
	Name   string `json:"name"`
	LastAt int64  `json:"last_message_at"`
	// Aliases holds the chat's other ids, and SendOnly marks a chat the owner lets this installation send to but never
	// read. IsGroup marks a group chat. All of them belong to the read contract; a hidden chat never appears at all.
	Aliases  []string `json:"aliases"`
	SendOnly bool     `json:"send_only,omitempty"`
	IsGroup  bool     `json:"is_group"`
}

type chatPage struct {
	Chats []chat `json:"chats"`
	Next  string `json:"next_after,omitempty"`
}

// chatKey is the position of one chat in the newest-activity-first listing: when its newest message arrived and its
// id. It is the opaque next_after cursor, encoded like the messages page key so no reader depends on its shape.
type chatKey struct {
	Activity int64
	ID       string
}

func (s *index) chats(ctx context.Context, query, after string, since int64, limit int) (chatPage, error) {
	page := chatPage{Chats: []chat{}}
	var position *chatKey
	if after != "" {
		body, err := base64.RawURLEncoding.DecodeString(after)
		if err != nil {
			return page, errors.New("invalid after cursor")
		}
		var key chatKey
		if json.Unmarshal(body, &key) != nil || key.ID == "" {
			return page, errors.New("invalid after cursor")
		}
		position = &key
	}
	statement := `SELECT c.id,c.name,COALESCE(MAX(m.sent_at),0) FROM chats c
 LEFT JOIN messages m ON m.chat_id=c.id`
	args := []any{}
	// A hidden chat is not listed at all. A send-only chat is listed by name and id, but never with a message time.
	if cond, condArgs := s.privacy.excluding("m.chat_id", modeHidden, modeSendOnly); cond != "" {
		statement += " AND " + cond
		args = append(args, condArgs...)
	}
	statement += ` WHERE (instr(lower(c.name),lower(?))>0 OR instr(c.id,?)>0)`
	args = append(args, query, query)
	if cond, condArgs := s.privacy.excluding("c.id", modeHidden); cond != "" {
		statement += " AND " + cond
		args = append(args, condArgs...)
	}
	statement += ` GROUP BY c.id`
	// Newest activity first: a page continues after the exact (last_message_at, id) it ended on, and since keeps only
	// chats whose newest message is at or after it.
	having := []string{}
	if position != nil {
		having = append(having, "(COALESCE(MAX(m.sent_at),0),c.id)<(?,?)")
		args = append(args, position.Activity, position.ID)
	}
	if since > 0 {
		having = append(having, "COALESCE(MAX(m.sent_at),0)>=?")
		args = append(args, since)
	}
	if len(having) > 0 {
		statement += " HAVING " + strings.Join(having, " AND ")
	}
	statement += ` ORDER BY COALESCE(MAX(m.sent_at),0) DESC,c.id DESC LIMIT ?`
	args = append(args, limit+1)
	rows, err := s.db.QueryContext(ctx, statement, args...)
	if err != nil {
		return page, err
	}
	defer rows.Close()
	for rows.Next() {
		c := chat{Aliases: []string{}}
		if err = rows.Scan(&c.ID, &c.Name, &c.LastAt); err != nil {
			return page, err
		}
		c.IsGroup = strings.HasSuffix(c.ID, "@"+string(types.GroupServer))
		page.Chats = append(page.Chats, c)
	}
	if len(page.Chats) > limit {
		page.Chats = page.Chats[:limit]
		last := page.Chats[limit-1]
		body, _ := json.Marshal(chatKey{last.LastAt, last.ID})
		page.Next = base64.RawURLEncoding.EncodeToString(body)
	}
	return page, rows.Err()
}

type change struct {
	Cursor     int64   `json:"cursor"`
	RecordedAt int64   `json:"recorded_at"`
	Message    message `json:"message"` // Current state, never a retained copy of deleted text.
}

type changePage struct {
	Changes []change `json:"changes"`
	Next    int64    `json:"next_after"`
	HasMore bool     `json:"has_more"`
}

func (s *index) changes(ctx context.Context, after int64, limit int) (changePage, error) {
	page := changePage{Changes: []change{}, Next: after}
	statement := "SELECT c.cursor,c.recorded_at," + messageColumns + ` FROM changes c
 JOIN messages m ON m.chat_id=c.chat_id AND m.id=c.message_id WHERE c.cursor>?`
	args := []any{after}
	if cond, condArgs := s.privacy.excluding("c.chat_id", modeHidden, modeSendOnly); cond != "" {
		statement += " AND " + cond
		args = append(args, condArgs...)
	}
	statement += " ORDER BY c.cursor LIMIT ?"
	args = append(args, limit+1)
	rows, err := s.db.QueryContext(ctx, statement, args...)
	if err != nil {
		return page, err
	}
	defer rows.Close()
	for rows.Next() {
		var c change
		if err = scanMessage(rows, &c.Message, &c.Cursor, &c.RecordedAt); err != nil {
			return page, err
		}
		page.Changes = append(page.Changes, c)
	}
	if len(page.Changes) > limit {
		page.HasMore = true
		page.Changes = page.Changes[:limit]
	}
	if len(page.Changes) > 0 {
		page.Next = page.Changes[len(page.Changes)-1].Cursor
	}
	return page, rows.Err()
}

// groupSenders returns up to limit distinct non-empty sender names of a chat's stored incoming messages, the ones who
// wrote most recently first. It serves the fallback name of a group with no stored subject, which is never stored.
func (s *index) groupSenders(ctx context.Context, chat string, limit int) ([]string, error) {
	rows, err := s.db.QueryContext(ctx, `SELECT m.sender_name FROM messages m
 WHERE m.chat_id=? AND m.from_me=0 AND m.sender_name<>'' GROUP BY m.sender_name ORDER BY MAX(m.sent_at) DESC LIMIT ?`, chat, limit)
	if err != nil {
		return nil, err
	}
	defer rows.Close()
	names := []string{}
	for rows.Next() {
		var name string
		if err = rows.Scan(&name); err != nil {
			return nil, err
		}
		names = append(names, name)
	}
	return names, rows.Err()
}

// purge deletes every stored row of the given chat ids: messages, changes and media always, the chat row too when the
// chat is hidden. Send receipts stay, because they hold no text. The write-ahead log is truncated afterwards so deleted
// content does not linger in a file beside the index.
func (s *index) purge(ctx context.Context, ids []string, deleteChats bool) error {
	if len(ids) == 0 {
		return nil
	}
	var list strings.Builder
	args := make([]any, len(ids))
	for i, id := range ids {
		if i > 0 {
			list.WriteByte(',')
		}
		list.WriteByte('?')
		args[i] = id
	}
	targets := []string{"messages WHERE chat_id IN (", "changes WHERE chat_id IN (", "media WHERE chat_id IN ("}
	if deleteChats {
		targets = append(targets, "chats WHERE id IN (")
	}
	tx, err := s.db.BeginTx(ctx, nil)
	if err != nil {
		return err
	}
	defer tx.Rollback()
	for _, target := range targets {
		if _, err = tx.ExecContext(ctx, "DELETE FROM "+target+list.String()+")", args...); err != nil {
			return err
		}
	}
	if err = tx.Commit(); err != nil {
		return err
	}
	_, err = s.db.ExecContext(ctx, "PRAGMA wal_checkpoint(TRUNCATE)")
	return err
}
