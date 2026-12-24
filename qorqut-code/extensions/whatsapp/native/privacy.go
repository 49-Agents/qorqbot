package main

import (
	"context"
	"encoding/json"
	"errors"
	"log"
	"os"
	"sort"
	"strings"
	"sync"
	"unicode/utf8"

	"go.mau.fi/whatsmeow/types"
)

// The owner's chat rules. A hidden chat is never stored, listed, read, searched, opened or sent to; a send-only chat is
// listed by name and id, can be sent to with an owner Signoff, and never stores or returns anything. A visible chat
// simply has no rule. The rules live in a file the host writes; this side only reads it, at start and on SIGHUP.
const (
	modeVisible  = "visible"
	modeHidden   = "hidden"
	modeSendOnly = "send_only"

	privacyVersion = 1
	privacyMaxID   = 256     // one chat id, in bytes
	privacyMaxIDs  = 10000   // rule ids and aliases in the whole file, so every SQL exclusion stays a bounded query
	privacyMaxFile = 1 << 20 // the rule file is a short JSON document; anything larger is not one
)

// errPrivacyRules is the one message for a rule file this side cannot use. It names neither the path nor an id.
var errPrivacyRules = errors.New("the chat privacy rules file is invalid")

// privacyRule is one entry of the owner's rule file: a chat id, its other ids and the mode. The file also carries a
// display name for the owner's panel; this side ignores it.
type privacyRule struct {
	ChatID  string   `json:"chat_id"`
	Aliases []string `json:"aliases"`
	Mode    string   `json:"mode"`
}

type privacyFile struct {
	Version int           `json:"version"`
	Chats   []privacyRule `json:"chats"`
}

// loadPrivacyRules reads the owner's rule file. A missing file means no rules at all; every other problem is
// errPrivacyRules, which is the fatal start error and the message a refused reload reports.
func loadPrivacyRules(path string) ([]privacyRule, error) {
	body, err := os.ReadFile(path)
	if errors.Is(err, os.ErrNotExist) {
		return nil, nil
	}
	if err != nil || len(body) > privacyMaxFile {
		return nil, errPrivacyRules
	}
	var file privacyFile
	if json.Unmarshal(body, &file) != nil || file.Version != privacyVersion {
		return nil, errPrivacyRules
	}
	rules := make([]privacyRule, 0, len(file.Chats))
	ids := 0
	for _, rule := range file.Chats {
		if (rule.Mode != modeHidden && rule.Mode != modeSendOnly) || !privacyID(rule.ChatID) {
			return nil, errPrivacyRules
		}
		ids++
		for _, alias := range rule.Aliases {
			if !privacyID(alias) {
				return nil, errPrivacyRules
			}
			ids++
		}
		rules = append(rules, privacyRule{ChatID: rule.ChatID, Aliases: append([]string(nil), rule.Aliases...), Mode: rule.Mode})
	}
	if ids > privacyMaxIDs {
		return nil, errPrivacyRules
	}
	return rules, nil
}

// privacyID reports whether one value is a possible chat id: nonempty, valid UTF-8 and at most 256 bytes.
func privacyID(id string) bool {
	return id != "" && len(id) <= privacyMaxID && utf8.ValidString(id) && !strings.ContainsRune(id, 0)
}

// privacy is the rule set the receiver and the index share: the rules as the owner wrote them and the expanded set of
// every id they cover. The index reads it on every query, so a hidden chat's rows can never be returned even when one
// survived a failed purge.
type privacy struct {
	mu       sync.RWMutex
	rules    []privacyRule
	expanded map[string]string
}

func (p *privacy) set(rules []privacyRule, expanded map[string]string) {
	p.mu.Lock()
	defer p.mu.Unlock()
	p.rules, p.expanded = rules, expanded
}

// current returns the loaded rules.
func (p *privacy) current() []privacyRule {
	if p == nil {
		return nil
	}
	p.mu.RLock()
	defer p.mu.RUnlock()
	return p.rules
}

// lookup returns the mode of one exact chat id.
func (p *privacy) lookup(id string) string {
	if p == nil {
		return modeVisible
	}
	p.mu.RLock()
	defer p.mu.RUnlock()
	if mode, ok := p.expanded[id]; ok {
		return mode
	}
	return modeVisible
}

// covers reports whether the expanded set already holds this exact id.
func (p *privacy) covers(id string) bool {
	if p == nil {
		return false
	}
	p.mu.RLock()
	defer p.mu.RUnlock()
	_, ok := p.expanded[id]
	return ok
}

// ids returns every expanded id whose mode is one of modes, sorted so a query is built the same way each time.
func (p *privacy) ids(modes ...string) []string {
	if p == nil {
		return nil
	}
	p.mu.RLock()
	defer p.mu.RUnlock()
	wanted := make(map[string]bool, len(modes))
	for _, mode := range modes {
		wanted[mode] = true
	}
	ids := make([]string, 0, len(p.expanded))
	for id, mode := range p.expanded {
		if wanted[mode] {
			ids = append(ids, id)
		}
	}
	sort.Strings(ids)
	return ids
}

// excluding returns the SQL condition and arguments that keep every id of the given modes out of a query on column.
// It is empty when no rule applies, so a query without rules reads exactly as it did before.
func (p *privacy) excluding(column string, modes ...string) (string, []any) {
	ids := p.ids(modes...)
	if len(ids) == 0 {
		return "", nil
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
	return column + " NOT IN (" + list.String() + ")", args
}

// place records the mode of one id. Two rules that name the same id are a host mistake; the stricter mode wins, so a
// hidden chat cannot become readable through a conflicting entry.
func place(expanded map[string]string, id, mode string) {
	if id == "" {
		return
	}
	if current, ok := expanded[id]; ok && privacyRank(current) >= privacyRank(mode) {
		return
	}
	expanded[id] = mode
}

func privacyRank(mode string) int {
	switch mode {
	case modeHidden:
		return 2
	case modeSendOnly:
		return 1
	}
	return 0
}

// expandPrivacy returns every id a rule covers: its chat id, the aliases the owner's file carries and the alternate JID
// the linked device knows for each of them. The device's own mapping is what hides a chat whose message arrives on its
// LID before the host has learned that LID.
func (r *receiver) expandPrivacy(ctx context.Context, rules []privacyRule) map[string]string {
	expanded := make(map[string]string, 2*len(rules))
	for _, rule := range rules {
		place(expanded, rule.ChatID, rule.Mode)
		for _, alias := range rule.Aliases {
			place(expanded, alias, rule.Mode)
		}
	}
	for _, rule := range rules {
		for _, id := range append([]string{rule.ChatID}, rule.Aliases...) {
			place(expanded, r.altJID(ctx, id), rule.Mode)
		}
	}
	return expanded
}

// altJID returns the other id the linked device knows for one chat id, or "" when it knows none.
func (r *receiver) altJID(ctx context.Context, id string) string {
	if r.client == nil || r.client.Store == nil || r.client.Store.LIDs == nil {
		return ""
	}
	jid, err := types.ParseJID(id)
	if err != nil || (jid.Server != types.DefaultUserServer && jid.Server != types.HiddenUserServer) {
		return ""
	}
	alt, err := r.client.Store.GetAltJID(ctx, jid.ToNonAD())
	if err != nil || alt.IsEmpty() {
		return ""
	}
	return alt.ToNonAD().String()
}

// loadPrivacy reads the rule file, expands it against the linked device and purges what it hides. An invalid file is
// returned as a fatal start error and never replaces the rules of a running process.
func (r *receiver) loadPrivacy(ctx context.Context, path string) error {
	rules, err := loadPrivacyRules(path)
	if err != nil {
		return err
	}
	r.index.privacy.set(rules, r.expandPrivacy(ctx, rules))
	r.purgePrivacy(ctx)
	return nil
}

// reloadPrivacy applies a SIGHUP. An unusable file keeps the previous rules and logs one fixed sentence, without a path
// or an id.
func (r *receiver) reloadPrivacy(ctx context.Context) {
	if r.privacyPath == "" {
		return
	}
	if err := r.loadPrivacy(ctx, r.privacyPath); err != nil {
		log.Print("Chat privacy rules were not reloaded; the previous rules are still in use")
	}
}

// refreshPrivacy expands the loaded rules again and purges once more. WhatsApp can teach this side an id after the last
// expansion: a reconnect, an app-state sync, or a message that first arrives on the chat's LID.
func (r *receiver) refreshPrivacy(ctx context.Context) {
	rules := r.index.privacy.current()
	r.index.privacy.set(rules, r.expandPrivacy(ctx, rules))
	r.purgePrivacy(ctx)
}

// purgePrivacy deletes what the rules hide. A hidden chat loses its chat row as well; a send-only chat keeps the row it
// is listed by.
func (r *receiver) purgePrivacy(ctx context.Context) {
	if err := r.index.purge(ctx, r.index.privacy.ids(modeHidden), true); err != nil {
		log.Print("Chat privacy purge failed; a hidden chat's stored rows may remain")
	}
	if err := r.index.purge(ctx, r.index.privacy.ids(modeSendOnly), false); err != nil {
		log.Print("Chat privacy purge failed; a send-only chat's stored rows may remain")
	}
}

// mode returns the owner's mode for one chat. It matches the chat's other ids too, so a rule written with a JID also
// covers a message that arrives on its LID and the other way round. A rule found only through an alias the expanded set
// does not hold yet is learned here: the set is expanded and purged once, so every later query filters that id as well.
func (r *receiver) mode(ctx context.Context, chatID string) string {
	mode := r.index.privacy.lookup(chatID)
	if mode != modeVisible {
		return mode
	}
	jid, err := types.ParseJID(chatID)
	if err != nil {
		return modeVisible
	}
	for _, alias := range r.contactAliases(ctx, jid) {
		if found := r.index.privacy.lookup(alias.String()); privacyRank(found) > privacyRank(mode) {
			mode = found
		}
	}
	if mode != modeVisible && !r.index.privacy.covers(chatID) {
		r.refreshPrivacy(ctx)
	}
	return mode
}
