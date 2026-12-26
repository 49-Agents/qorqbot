package main

import (
	"cmp"
	"context"
	"errors"
	"fmt"
	"log"
	"sync"
	"sync/atomic"
	"time"

	"go.mau.fi/whatsmeow"
	"go.mau.fi/whatsmeow/appstate"
	"go.mau.fi/whatsmeow/proto/waE2E"
	"go.mau.fi/whatsmeow/types"
	"go.mau.fi/whatsmeow/types/events"
	"google.golang.org/protobuf/reflect/protoreflect"
)

type indexErrorStage int

const (
	historyChatParse indexErrorStage = iota
	historyMessageParse
	messageStore
	chatStore
	encryptedEditDecrypt
	contactLookup
)

var indexErrorStageNames = [...]string{"history_chat_parse", "history_message_parse", "message_store", "chat_store", "encrypted_edit_decrypt", "contact_lookup"}

type receiver struct {
	ctx            context.Context
	mu             sync.Mutex // serializes events with stop
	stopped        bool
	index          *index
	client         *whatsmeow.Client
	media          mediaDownloader
	mediaMu        sync.Mutex // one download at a time: a whole file is held in memory
	writer         *textSender
	groups         groupLister
	groupNames     bool // the joined groups' subjects were stored by this process
	managedSend    bool
	privacyPath    string
	errors         atomic.Int64 // all stages together
	errorsByStage  [len(indexErrorStageNames)]atomic.Int64
	historyBatches atomic.Int64
	lastReceived   atomic.Int64
	fatal          chan error
}

func (r *receiver) stop() {
	r.mu.Lock()
	defer r.mu.Unlock()
	r.stopped = true
}

// privateContent reports disappearing or view-once content anywhere in m; very deep nesting counts as such.
func privateContent(m protoreflect.Message, depth int) (omit bool) {
	if !m.IsValid() {
		return false
	}
	if depth > 20 {
		return true
	}
	m.Range(func(f protoreflect.FieldDescriptor, v protoreflect.Value) bool {
		switch name := f.Name(); {
		case name == "ephemeralMessage", name == "viewOnceMessage", name == "viewOnceMessageV2", name == "viewOnceMessageV2Extension":
			omit = true
		case name == "viewOnce" && f.Kind() == protoreflect.BoolKind:
			omit = v.Bool()
		case (name == "expiration" || name == "ephemeralExpiration") && f.Kind() == protoreflect.Uint32Kind:
			omit = v.Uint() > 0
		case f.Kind() != protoreflect.MessageKind || f.IsMap():
		case f.IsList():
			for i, list := 0, v.List(); i < list.Len() && !omit; i++ {
				omit = privateContent(list.Get(i).Message(), depth+1)
			}
		default:
			omit = privateContent(v.Message(), depth+1)
		}
		return !omit
	})
	return omit
}

func extract(evt *events.Message, source string, omitChat bool) (message, bool) {
	e := *evt
	if e.RawMessage != nil {
		e.UnwrapRaw()
	}
	if e.Message == nil || !isChatJID(e.Info.Chat) {
		return message{}, false
	}
	m := message{ChatID: e.Info.Chat.ToNonAD().String(), ID: e.Info.ID, Sender: e.Info.Sender.ToNonAD().String(),
		SenderName: e.Info.PushName, FromMe: e.Info.IsFromMe, SentAt: e.Info.Timestamp.Unix(),
		Kind: "unsupported", State: "active", Edited: e.IsEdit, Source: source, version: e.Info.Timestamp.UnixMilli()}
	if p := e.Message.GetProtocolMessage(); p != nil {
		switch p.GetType() {
		case waE2E.ProtocolMessage_REVOKE:
			m.ID, m.Kind, m.State = p.GetKey().GetID(), "deleted", "deleted"
			return m, m.ID != ""
		case waE2E.ProtocolMessage_MESSAGE_EDIT:
			m.ID, m.Edited = p.GetKey().GetID(), true
			if ms := p.GetTimestampMS(); ms > 0 {
				m.version = ms
			}
			e.Message = p.GetEditedMessage()
		default:
			return message{}, false
		}
	}
	body := e.Message
	if body == nil || m.ID == "" {
		return message{}, false
	}
	if omitChat || e.IsEphemeral || e.IsViewOnce || privateContent(body.ProtoReflect(), 0) {
		m.Kind, m.State = "ephemeral_or_view_once", "omitted"
		return m, true
	}
	switch {
	case body.Conversation != nil:
		m.Kind, m.Text = "text", body.GetConversation()
	case body.ExtendedTextMessage != nil:
		m.Kind, m.Text = "text", body.ExtendedTextMessage.GetText()
	case body.ImageMessage != nil:
		f := body.ImageMessage
		m.Kind, m.Text = "image", f.GetCaption()
		m.media = newMediaDetails(m.Kind, f, f.GetMimetype(), f.GetFileLength(), "", false, 0)
	case body.VideoMessage != nil:
		f := body.VideoMessage
		m.Kind, m.Text = "video", f.GetCaption()
		m.media = newMediaDetails(m.Kind, f, f.GetMimetype(), f.GetFileLength(), "", false, f.GetSeconds())
	case body.DocumentMessage != nil:
		f := body.DocumentMessage
		m.Kind, m.Text = "document", f.GetCaption()
		m.media = newMediaDetails(m.Kind, f, f.GetMimetype(), f.GetFileLength(), cmp.Or(f.GetFileName(), f.GetTitle()), false, 0)
	case body.AudioMessage != nil:
		f := body.AudioMessage
		m.Kind = "audio"
		m.media = newMediaDetails(m.Kind, f, f.GetMimetype(), f.GetFileLength(), "", f.GetPTT(), f.GetSeconds())
	case body.StickerMessage != nil:
		m.Kind = "sticker"
	case body.ReactionMessage != nil:
		m.Kind, m.Text = "reaction", body.ReactionMessage.GetText()
	}
	return m, true
}

type groupLister interface {
	GetJoinedGroups(context.Context) ([]*types.GroupInfo, error)
}

func (r *receiver) recordGroupSubject(ctx context.Context, jid types.JID, name string) {
	if name == "" || jid.Server != types.GroupServer {
		return
	}
	// A hidden chat keeps no row, not even for its subject.
	if id := jid.ToNonAD().String(); r.mode(ctx, id) != modeHidden && r.index.nameChat(ctx, id, name) != nil {
		r.failed(chatStore)
	}
}

// backfillGroupNames succeeds once per process; a failed listing is retried at the next connect.
func (r *receiver) backfillGroupNames(ctx context.Context) {
	if r.groupNames || r.groups == nil {
		return
	}
	ctx, cancel := context.WithTimeout(ctx, 30*time.Second)
	defer cancel()
	groups, err := r.groups.GetJoinedGroups(ctx)
	if err != nil {
		r.failed(chatStore)
		return
	}
	r.groupNames = true
	for _, group := range groups {
		if ctx.Err() != nil {
			return
		}
		r.recordGroupSubject(ctx, group.JID, group.GroupName.Name)
	}
}

// failed counts an indexing failure. Only the stage is logged, never content, IDs or keys.
func (r *receiver) failed(stage indexErrorStage) {
	r.errors.Add(1)
	r.errorsByStage[stage].Add(1)
	log.Printf("WhatsApp indexing failed at %s; status reports incomplete coverage", indexErrorStageNames[stage])
}

// abort asks serve to end with err.
func (r *receiver) abort(err error) {
	select {
	case r.fatal <- err:
	default:
	}
}

func (r *receiver) account(ctx context.Context) bool {
	if r.client.Store.ID == nil {
		return false
	}
	err := r.index.bindAccount(ctx, r.client.Store.ID.ToNonAD().String())
	if err != nil {
		r.abort(fmt.Errorf("account binding failed: %w", err))
	}
	return err == nil
}

func (r *receiver) record(ctx context.Context, evt *events.Message, source string, omit bool) {
	e := *evt // other event handlers keep the original
	if e.RawMessage != nil {
		e.UnwrapRaw()
	}
	// Newer clients wrap an edit in one more layer of encryption.
	if enc := e.Message.GetSecretEncryptedMessage(); enc != nil && enc.GetSecretEncType() == waE2E.SecretEncryptedMessage_MESSAGE_EDIT {
		target := enc.GetTargetMessageKey().GetID()
		if target == "" {
			r.failed(encryptedEditDecrypt)
			return
		}
		if !omit && !e.IsEphemeral && !e.IsViewOnce && !privateContent(e.Message.ProtoReflect(), 0) {
			body, err := r.client.DecryptSecretEncryptedMessage(ctx, &e)
			if err != nil {
				r.failed(encryptedEditDecrypt)
				return
			}
			e.RawMessage, e.Message = body, body
		}
		e.Info.ID, e.IsEdit = target, true
	}
	m, ok := extract(&e, source, omit)
	if !ok {
		return
	}
	r.normalizeSentMessage(ctx, &m)
	switch r.mode(ctx, m.ChatID) {
	case modeHidden:
		return
	case modeSendOnly:
		// Nothing readable is stored, only the receipt of the owner's own send.
		r.confirmSent(ctx, m, false)
	default:
		if r.index.put(ctx, m) != nil {
			r.failed(messageStore)
			return
		}
		r.confirmSent(ctx, m, true)
		r.lastReceived.Store(time.Now().Unix())
	}
	r.nameFromEvent(ctx, evt, m.ChatID)
}

func (r *receiver) nameFromEvent(ctx context.Context, evt *events.Message, chatID string) {
	if evt.Info.IsGroup {
		return
	}
	fallback := evt.Info.PushName
	if evt.Info.IsFromMe {
		fallback = ""
	}
	if r.index.renameChat(ctx, chatID, r.contactName(ctx, r.contactAliases(ctx, evt.Info.Chat), fallback)) != nil {
		r.failed(chatStore)
	}
}

func (r *receiver) event(evt any) {
	r.mu.Lock()
	defer r.mu.Unlock()
	ctx := cmp.Or(r.ctx, context.Background())
	if r.stopped || ctx.Err() != nil {
		return
	}
	contact := func(jid types.JID) {
		if r.account(ctx) {
			r.refreshContact(ctx, jid)
		}
	}
	switch e := evt.(type) {
	case *events.Connected:
		if r.account(ctx) {
			r.refreshPrivacy(ctx)
			r.backfillGroupNames(ctx)
			r.refreshContactNames(ctx)
		}
	case *events.AppStateSyncComplete:
		if e.Name == appstate.WAPatchCriticalUnblockLow && r.account(ctx) {
			r.refreshPrivacy(ctx)
			r.refreshContactNames(ctx)
		}
	case *events.GroupInfo:
		if r.account(ctx) && e.Name != nil {
			r.recordGroupSubject(ctx, e.JID, e.Name.Name)
		}
	case *events.JoinedGroup:
		if r.account(ctx) {
			r.recordGroupSubject(ctx, e.JID, e.GroupName.Name)
		}
	case *events.Contact:
		contact(e.JID)
	case *events.PushName:
		contact(e.JID)
	case *events.BusinessName:
		contact(e.JID)
	case *events.Message:
		if r.account(ctx) {
			r.record(ctx, e, "live", false)
		}
	case *events.HistorySync:
		if r.account(ctx) {
			r.history(ctx, e)
		}
	case *events.LoggedOut:
		r.abort(errors.New("WhatsApp unlinked this device; operator pairing is required"))
	}
}

func (r *receiver) history(ctx context.Context, e *events.HistorySync) {
	for _, c := range e.Data.GetConversations() {
		if ctx.Err() != nil {
			return
		}
		jid, err := types.ParseJID(c.GetID())
		if err != nil {
			r.failed(historyChatParse)
			continue
		}
		if !isChatJID(jid) {
			continue
		}
		id := jid.ToNonAD().String()
		mode := r.mode(ctx, id)
		if mode == modeHidden {
			continue
		}
		name := c.GetName()
		if jid.Server != types.GroupServer {
			name = r.contactName(ctx, r.contactAliases(ctx, jid), name)
		}
		if r.index.nameChat(ctx, id, name) != nil {
			r.failed(chatStore)
		}
		// A send-only chat is listed by name; its history is never stored.
		if mode == modeSendOnly {
			continue
		}
		for _, item := range c.GetMessages() {
			if ctx.Err() != nil {
				return
			}
			web := item.GetMessage()
			// A stub without a body has nothing to index and is no failure.
			if web.GetMessage() == nil {
				continue
			}
			if msg, err := r.client.ParseWebMessage(jid, web); err != nil {
				r.failed(historyMessageParse)
			} else {
				r.record(ctx, msg, "history", c.GetEphemeralExpiration() > 0)
			}
		}
	}
	r.historyBatches.Add(1)
}
