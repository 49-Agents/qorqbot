package main

import (
	"context"
	"encoding/hex"
	"sort"
	"strings"
)

type sentMessage struct {
	ChatID     string     `json:"chat_id"`
	ChatName   string     `json:"chat_name"`
	ID         string     `json:"id"`
	SentAt     int64      `json:"sent_at"`
	Kind       string     `json:"kind"`
	Text       string     `json:"text"`
	TextLength int        `json:"text_length"`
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

func (s *index) sent(ctx context.Context, chat, query, kind, sha256, messageID string, since int64, limit int) (map[string]any, error) {
	where, args := []string{"m.from_me=1", "m.state='active'", "m.sent_at>=?"}, []any{since}
	if cond, values := s.privacy.excluding("m.chat_id", modeHidden, modeSendOnly); cond != "" {
		where, args = append(where, cond), append(args, values...)
	}
	if chat != "" {
		where, args = append(where, "m.chat_id=?"), append(args, chat)
	}
	if query != "" {
		where, args = append(where, "instr(lower(m.text),lower(?))>0"), append(args, query)
	}
	if kind != "" {
		where, args = append(where, "m.kind=?"), append(args, kind)
	}
	if messageID != "" {
		where, args = append(where, "m.id=?"), append(args, messageID)
	}
	if sha256 != "" {
		where, args = append(where, "lower(hex(d.file_sha256))=?"), append(args, sha256)
	}
	args = append(args, limit)
	rows, err := s.db.QueryContext(ctx, `SELECT m.chat_id,COALESCE(c.name,''),m.id,m.sent_at,m.kind,m.text,
        COALESCE(d.file_name,''),COALESCE(d.file_length,0),COALESCE(d.mime_type,''),COALESCE(d.file_sha256,X''),
        COALESCE(d.kind,''),COALESCE(d.media_type,'')
        FROM messages m LEFT JOIN chats c ON c.id=m.chat_id LEFT JOIN media d ON d.chat_id=m.chat_id AND d.message_id=m.id WHERE `+strings.Join(where, " AND ")+` ORDER BY m.sent_at DESC,m.chat_id DESC,m.id DESC LIMIT ?`, args...)
	if err != nil {
		return nil, err
	}
	messages := []sentMessage{}
	for rows.Next() {
		var m sentMessage
		var sum []byte
		var mediaKind, mediaType string
		if err = rows.Scan(&m.ChatID, &m.ChatName, &m.ID, &m.SentAt, &m.Kind, &m.Text, &m.FileName, &m.Size, &m.MimeType, &sum, &mediaKind, &mediaType); err != nil {
			rows.Close()
			return nil, err
		}
		expected, ok := mediaKinds[m.Kind]
		m.CanOpen = ok && mediaKind == m.Kind && mediaType == string(expected) && m.Size <= maxMediaBytes
		chars := []rune(m.Text)
		m.TextLength = len(chars)
		if len(chars) > 1000 {
			m.Text = string(chars[:1000])
		}
		if len(sum) == 32 {
			m.SHA256 = hex.EncodeToString(sum)
		}
		messages = append(messages, m)
	}
	err = rows.Err()
	rows.Close()
	if err != nil {
		return nil, err
	}
	for i := range messages {
		m := &messages[i]
		if s.modeOf(ctx, m.ChatID) != modeVisible {
			continue
		}
		if m.SHA256 == "" {
			continue
		}
		condition, values := s.privacy.excluding("m.chat_id", modeHidden, modeSendOnly)
		statement := `SELECT m.chat_id,m.id,m.kind,d.kind,d.media_type,d.file_length FROM media d JOIN messages m ON m.chat_id=d.chat_id AND m.id=d.message_id WHERE m.from_me=1 AND m.state='active' AND d.file_sha256=? AND NOT (m.chat_id=? AND m.id=?)`
		params := []any{}
		sum, _ := hex.DecodeString(m.SHA256)
		params = append(params, sum, m.ChatID, m.ID)
		if condition != "" {
			statement += " AND " + condition
			params = append(params, values...)
		}
		statement += " ORDER BY m.sent_at DESC LIMIT 100"
		found, e := s.db.QueryContext(ctx, statement, params...)
		if e != nil {
			return nil, e
		}
		for found.Next() {
			var c sentCopy
			var kind, mediaKind, mediaType string
			var size int64
			if e = found.Scan(&c.ChatID, &c.MessageID, &kind, &mediaKind, &mediaType, &size); e != nil {
				found.Close()
				return nil, e
			}
			expected, ok := mediaKinds[kind]
			c.CanOpen = ok && mediaKind == kind && mediaType == string(expected) && size <= maxMediaBytes
			m.Copies = append(m.Copies, c)
		}
		e = found.Err()
		found.Close()
		if e != nil {
			return nil, e
		}
		allowed := m.Copies[:0]
		for _, c := range m.Copies {
			if s.modeOf(ctx, c.ChatID) == modeVisible {
				allowed = append(allowed, c)
			}
		}
		m.Copies = allowed
		sort.SliceStable(m.Copies, func(i, j int) bool { return m.Copies[i].CanOpen && !m.Copies[j].CanOpen })
		if len(m.Copies) > 3 {
			m.Copies = m.Copies[:3]
		}
	}
	kept := messages[:0]
	for _, m := range messages {
		if s.modeOf(ctx, m.ChatID) == modeVisible {
			kept = append(kept, m)
		}
	}
	return map[string]any{"messages": kept}, nil
}
