package main

import (
	"context"
	"crypto/sha256"
	"database/sql"
	"encoding/hex"
	"encoding/json"
	"errors"
	"io"
	"regexp"
	"slices"
	"strings"
	"sync"
	"time"
	"unicode/utf8"

	"go.mau.fi/whatsmeow"
	"go.mau.fi/whatsmeow/proto/waE2E"
	"go.mau.fi/whatsmeow/types"
	"google.golang.org/protobuf/proto"
)

type sendInput struct {
	ChatID    string `json:"chat_id" jsonschema:"Exact chat ID listed by whatsapp_read (action chats); never a contact name."`
	Text      string `json:"text" jsonschema:"Plain text to send from the owner's personal account, at most 16384 UTF-8 bytes."`
	RequestID string `json:"request_id" jsonschema:"Unique ID for this intended message, 1-128 ASCII letters, digits, dots, underscores, colons or hyphens. Always reuse it with identical arguments after a timeout or retry; repeating a recorded request never sends again."`
}

var sendRequestID = regexp.MustCompile(`^[A-Za-z0-9._:-]{1,128}$`)

func (in sendInput) validate() error {
	jid, err := types.ParseJID(in.ChatID)
	if err != nil || jid.User == "" || jid.ToNonAD() != jid || jid.String() != in.ChatID || !isChatJID(jid) {
		return errors.New("chat_id must be an exact direct or group chat ID from whatsapp_read")
	}
	if !sendRequestID.MatchString(in.RequestID) || !utf8.ValidString(in.Text) || strings.TrimSpace(in.Text) == "" || len(in.Text) > 16384 {
		return errors.New("invalid request_id or text; text must be nonempty and at most 16384 UTF-8 bytes")
	}
	return nil
}

// Both mean nothing was reserved or sent; the managed route answers 503 and 409 for them.
type unavailableError string

func (e unavailableError) Error() string { return string(e) }

type conflictError string

func (e conflictError) Error() string { return string(e) }

// payloadFingerprint is part of the host protocol: SHA-256 of Go's JSON array, HTML escaping included.
func payloadFingerprint(values ...string) string {
	body, _ := json.Marshal(values)
	sum := sha256.Sum256(body)
	return hex.EncodeToString(sum[:])
}

type sendResult struct {
	RequestID string `json:"request_id"`
	ChatID    string `json:"chat_id"`
	MessageID string `json:"message_id"`
	State     string `json:"state"` // accepted or unknown, never delivered or read
	SentAt    int64  `json:"sent_at,omitempty"`
	Indexed   bool   `json:"indexed"`
	Detail    string `json:"detail"`
}

type sendRecord struct {
	sendResult
	fingerprint string
	sender      string
}

type linkState interface {
	IsConnected() bool
	IsLoggedIn() bool
}

// isOnline wants an interface: a nil *whatsmeow.Client passed here would not compare to nil.
func isOnline(c linkState) bool { return c != nil && c.IsConnected() && c.IsLoggedIn() }

type sendTransport interface {
	IsConnected() bool
	IsLoggedIn() bool
	GenerateMessageID() types.MessageID
	SendMessage(context.Context, types.JID, *waE2E.Message, ...whatsmeow.SendRequestExtra) (whatsmeow.SendResponse, error)
	UploadReader(context.Context, io.Reader, io.ReadWriteSeeker, whatsmeow.MediaType) (whatsmeow.UploadResponse, error)
}

type textSender struct {
	mu     sync.Mutex
	index  *index
	client sendTransport
}

func (s *index) sendRecord(ctx context.Context, requestID string) (rec sendRecord, err error) {
	err = s.db.QueryRowContext(ctx, "SELECT request_id,fingerprint,chat_id,message_id,state,sender,sent_at FROM send_requests WHERE request_id=?", requestID).
		Scan(&rec.RequestID, &rec.fingerprint, &rec.ChatID, &rec.MessageID, &rec.State, &rec.sender, &rec.SentAt)
	return
}

// describe completes a receipt and adds a visible chat's missing index row, never replacing a later one.
func (s *textSender) describe(ctx context.Context, rec sendRecord, kind, text string) sendResult {
	if rec.State != "accepted" {
		rec.Detail = "Send outcome is unknown. This request will not be sent again automatically. Reuse the same request_id and arguments to check it; do not create a new ID to retry an uncertain send."
		return rec.sendResult
	}
	rec.Detail = "Accepted by WhatsApp or observed in a synced outgoing message; this does not confirm recipient delivery or reading."
	if s.index.privacy.lookup(rec.ChatID) != modeVisible {
		return rec.sendResult
	}
	var err error
	if rec.Indexed, err = s.index.stored(ctx, rec.ChatID, rec.MessageID); err == nil && !rec.Indexed {
		rec.Indexed = s.index.put(ctx, message{ChatID: rec.ChatID, ID: rec.MessageID, Sender: rec.sender, FromMe: true,
			SentAt: rec.SentAt, Kind: kind, Text: text, State: "active", Source: "live", version: rec.SentAt * 1000}) == nil
	}
	if !rec.Indexed {
		rec.Detail += " Local indexing failed; retry the identical request to repair it without sending again."
	}
	return rec.sendResult
}

func (s *textSender) send(ctx context.Context, in sendInput) (sendResult, error) {
	if err := in.validate(); err != nil {
		return sendResult{}, err
	}
	// Serializes reservation and sending across clients.
	s.mu.Lock()
	defer s.mu.Unlock()
	if err := ctx.Err(); err != nil {
		return sendResult{}, unavailableError("send request expired before processing; retry with the same request_id")
	}
	fingerprint := payloadFingerprint(in.ChatID, in.Text)
	rec, err := s.index.sendRecord(ctx, in.RequestID)
	if err == nil {
		if rec.fingerprint != fingerprint {
			return sendResult{}, conflictError("request_id already belongs to different text or recipient")
		}
		return s.describe(ctx, rec, "text", in.Text), nil
	} else if !errors.Is(err, sql.ErrNoRows) {
		return sendResult{}, unavailableError("cannot inspect send receipt; nothing was sent by this call")
	}
	if known, err := s.index.chatListed(ctx, in.ChatID); err != nil || !known {
		return sendResult{}, errors.New("recipient must be a chat listed by whatsapp_read (action chats)")
	}
	if !isOnline(s.client) {
		return sendResult{}, unavailableError("WhatsApp is disconnected; nothing was sent by this call")
	}
	var owner string
	if err = s.index.db.QueryRowContext(ctx, "SELECT value FROM metadata WHERE key='account'").Scan(&owner); err != nil || owner == "" {
		return sendResult{}, errors.New("index is not bound to a linked account; nothing was sent")
	}
	rec = sendRecord{sendResult: sendResult{RequestID: in.RequestID, ChatID: in.ChatID, MessageID: s.client.GenerateMessageID(), State: "unknown"},
		fingerprint: fingerprint, sender: owner}
	// Committed first: after a crash the outcome reads unknown and is never replayed.
	if s.index.exec(ctx, "INSERT INTO send_requests(request_id,fingerprint,chat_id,message_id,state,sender,created_at) VALUES(?,?,?,?,?,?,?)",
		rec.RequestID, rec.fingerprint, rec.ChatID, rec.MessageID, rec.State, rec.sender, time.Now().Unix()) != nil {
		return sendResult{}, unavailableError("could not reserve send request; nothing was sent by this call")
	}
	jid, _ := types.ParseJID(in.ChatID)
	sendCtx, cancel := context.WithTimeout(ctx, 20*time.Second)
	defer cancel()
	resp, sendErr := s.client.SendMessage(sendCtx, jid, &waE2E.Message{Conversation: proto.String(in.Text)},
		whatsmeow.SendRequestExtra{ID: rec.MessageID, Timeout: 15 * time.Second, CheckPermissions: true})
	// Local writes go on even when the caller has gone.
	saveCtx, saveCancel := context.WithTimeout(context.WithoutCancel(ctx), 5*time.Second)
	defer saveCancel()
	if sendErr == nil && resp.ID == rec.MessageID && !resp.Timestamp.IsZero() {
		if !resp.Sender.IsEmpty() {
			rec.sender = resp.Sender.ToNonAD().String()
		}
		if s.index.exec(saveCtx, "UPDATE send_requests SET state='accepted',sender=?,sent_at=? WHERE request_id=?",
			rec.sender, resp.Timestamp.Unix(), rec.RequestID) == nil {
			rec.State, rec.SentAt = "accepted", resp.Timestamp.Unix()
		}
	}
	// A synced copy may have settled the receipt meanwhile; that evidence wins.
	if saved, readErr := s.index.sendRecord(saveCtx, in.RequestID); readErr == nil {
		rec = saved
	}
	return s.describe(saveCtx, rec, "text", in.Text), nil
}

// normalizeSentMessage files an own-device copy under the chat ID the send named.
func (r *receiver) normalizeSentMessage(ctx context.Context, m *message) {
	if !m.FromMe {
		return
	}
	var chatID string
	switch err := r.index.db.QueryRowContext(ctx, "SELECT chat_id FROM send_requests WHERE message_id=?", m.ID).Scan(&chatID); {
	case errors.Is(err, sql.ErrNoRows):
	case err != nil:
		r.failed(messageStore)
	case chatID != m.ChatID:
		if jid, err := types.ParseJID(m.ChatID); err == nil &&
			slices.ContainsFunc(r.contactAliases(ctx, jid), func(a types.JID) bool { return a.String() == chatID }) {
			m.ChatID = chatID
		}
	}
}

// confirmSent settles an unknown receipt by a sent copy, taking the time of its row when it was stored.
func (r *receiver) confirmSent(ctx context.Context, m message, stored bool) {
	if !m.FromMe {
		return
	}
	at, args := "?", []any{m.SentAt}
	if stored {
		at, args = "(SELECT sent_at FROM messages WHERE chat_id=? AND id=?)", []any{m.ChatID, m.ID}
	}
	if r.index.exec(ctx, "UPDATE send_requests SET state='accepted',sent_at="+at+",sender=? WHERE message_id=? AND chat_id=? AND state='unknown'",
		append(args, m.Sender, m.ID, m.ChatID)...) != nil {
		r.failed(messageStore)
	}
}
