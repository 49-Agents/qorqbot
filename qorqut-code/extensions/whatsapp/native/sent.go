package main

import (
	"context"
	"database/sql"
	"encoding/hex"
	"slices"
	"sort"
)

type sentMessage struct {
	ChatID     string     `json:"chat_id"`
	ChatName   string     `json:"chat_name"`
	ID         string     `json:"id"`
	SentAt     int64      `json:"sent_at"`
	Kind       string     `json:"kind"`
	Text       string     `json:"text"`
	TextLength int        `json:"text_length"` // runes, before the cut to 1000
	FileName   string     `json:"file_name,omitempty"`
	Size       int64      `json:"size,omitempty"`
	MimeType   string     `json:"mime_type,omitempty"`
	CanOpen    bool       `json:"can_open"`
	SHA256     string     `json:"sha256,omitempty"`
	Copies     []sentCopy `json:"copies,omitempty"`
}

type sentCopy struct {
	ChatID    string `json:"chat_id"`
	MessageID string `json:"message_id"`
	CanOpen   bool   `json:"can_open"`
}

func openable(kind, mediaKind, mediaType string, size int64) bool {
	expected, ok := mediaKinds[kind]
	return ok && mediaKind == kind && mediaType == string(expected) && size <= maxMediaBytes
}

func (s *index) sent(ctx context.Context, chat string, query string, kind string, sha256 string, messageID string, since int64, limit int) (map[string]any, error) {
	var where sqlFilter
	where.and("m.from_me=1 AND m.state='active' AND m.sent_at>=?", since)
	s.privacy.exclude(&where, "m.chat_id", modeHidden, modeSendOnly)
	where.andIf("m.chat_id=?", chat)
	where.andIf("instr(lower(m.text),lower(?))>0", query)
	where.andIf("m.kind=?", kind)
	where.andIf("m.id=?", messageID)
	where.andIf("lower(hex(d.file_sha256))=?", sha256)
	messages, _, err := scanRows(ctx, s.db, `SELECT m.chat_id,COALESCE(c.name,''),m.id,m.sent_at,m.kind,m.text,
 COALESCE(d.file_name,''),COALESCE(d.file_length,0),COALESCE(d.mime_type,''),COALESCE(d.file_sha256,X''),
 COALESCE(d.kind,''),COALESCE(d.media_type,'')
 FROM messages m LEFT JOIN chats c ON c.id=m.chat_id LEFT JOIN media d ON d.chat_id=m.chat_id AND d.message_id=m.id
 WHERE `+where.String()+" ORDER BY m.sent_at DESC,m.chat_id DESC,m.id DESC LIMIT ?",
		func(rows *sql.Rows, m *sentMessage) error {
			var sum []byte
			var mediaKind, mediaType string
			err := rows.Scan(&m.ChatID, &m.ChatName, &m.ID, &m.SentAt, &m.Kind, &m.Text, &m.FileName, &m.Size, &m.MimeType,
				&sum, &mediaKind, &mediaType)
			m.CanOpen = openable(m.Kind, mediaKind, mediaType, m.Size)
			chars := []rune(m.Text)
			if m.TextLength = len(chars); len(chars) > 1000 {
				m.Text = string(chars[:1000])
			}
			if len(sum) == 32 {
				m.SHA256 = hex.EncodeToString(sum)
			}
			return err
		}, append(where.args, limit)...)
	if err != nil {
		return nil, err
	}
	for i := range messages {
		m := &messages[i]
		if s.modeOf(ctx, m.ChatID) != modeVisible || m.SHA256 == "" {
			continue
		}
		sum, _ := hex.DecodeString(m.SHA256)
		var same sqlFilter
		same.and("m.from_me=1 AND m.state='active' AND d.file_sha256=? AND NOT (m.chat_id=? AND m.id=?)", sum, m.ChatID, m.ID)
		s.privacy.exclude(&same, "m.chat_id", modeHidden, modeSendOnly)
		copies, _, err := scanRows(ctx, s.db, `SELECT m.chat_id,m.id,m.kind,d.kind,d.media_type,d.file_length
 FROM media d JOIN messages m ON m.chat_id=d.chat_id AND m.id=d.message_id
 WHERE `+same.String()+" ORDER BY m.sent_at DESC LIMIT 100",
			func(rows *sql.Rows, c *sentCopy) error {
				var kind, mediaKind, mediaType string
				var size int64
				err := rows.Scan(&c.ChatID, &c.MessageID, &kind, &mediaKind, &mediaType, &size)
				c.CanOpen = openable(kind, mediaKind, mediaType, size)
				return err
			}, same.args...)
		if err != nil {
			return nil, err
		}
		copies = slices.DeleteFunc(copies, func(c sentCopy) bool { return s.modeOf(ctx, c.ChatID) != modeVisible })
		sort.SliceStable(copies, func(a, b int) bool { return copies[a].CanOpen && !copies[b].CanOpen })
		m.Copies = copies[:min(len(copies), 3)]
	}
	// Checked again last: a lookup above may have learned a rule for another ID.
	messages = slices.DeleteFunc(messages, func(m sentMessage) bool { return s.modeOf(ctx, m.ChatID) != modeVisible })
	return map[string]any{"messages": messages}, nil
}
