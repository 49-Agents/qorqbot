package main

import (
	"context"
	"encoding/json"
	"errors"
	"log"
	"os"
	"slices"
	"strings"
	"sync"
	"unicode/utf8"

	"go.mau.fi/whatsmeow/types"
)

const (
	modeVisible  = "visible"
	modeHidden   = "hidden"
	modeSendOnly = "send_only"

	privacyVersion = 1
	privacyMaxID   = 256   // bytes
	privacyMaxIDs  = 10000 // chat IDs and aliases in the whole file
	privacyMaxFile = 1 << 20
)

var errPrivacyRules = errors.New("the chat privacy rules file is invalid")

var privacyRank = map[string]int{modeSendOnly: 1, modeHidden: 2}

type privacyRule struct {
	ChatID  string   `json:"chat_id"`
	Aliases []string `json:"aliases"`
	Mode    string   `json:"mode"`
}

type privacyFile struct {
	Version int           `json:"version"`
	Chats   []privacyRule `json:"chats"`
}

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
	total := 0
	for i, rule := range file.Chats {
		ids := append([]string{rule.ChatID}, rule.Aliases...)
		total += len(ids)
		if rule.Mode != modeHidden && rule.Mode != modeSendOnly || slices.ContainsFunc(ids, func(id string) bool {
			return id == "" || len(id) > privacyMaxID || !utf8.ValidString(id) || strings.ContainsRune(id, 0)
		}) {
			return nil, errPrivacyRules
		}
		file.Chats[i].Aliases = append([]string(nil), rule.Aliases...)
	}
	if total > privacyMaxIDs {
		return nil, errPrivacyRules
	}
	return append([]privacyRule{}, file.Chats...), nil
}

// privacy holds the rules as written and, in expanded, the mode of every ID they cover.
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

func (p *privacy) current() []privacyRule {
	p.mu.RLock()
	defer p.mu.RUnlock()
	return p.rules
}

func (p *privacy) find(id string) (mode string, found bool) {
	if p != nil {
		p.mu.RLock()
		defer p.mu.RUnlock()
		mode, found = p.expanded[id]
	}
	return
}

func (p *privacy) lookup(id string) string {
	if mode, found := p.find(id); found {
		return mode
	}
	return modeVisible
}

func (p *privacy) ids(modes ...string) (ids []string) {
	if p != nil {
		p.mu.RLock()
		defer p.mu.RUnlock()
		for id, mode := range p.expanded {
			if slices.Contains(modes, mode) {
				ids = append(ids, id)
			}
		}
		slices.Sort(ids)
	}
	return ids
}

func (p *privacy) exclude(f *sqlFilter, column string, modes ...string) {
	if ids := p.ids(modes...); len(ids) > 0 {
		list, args := placeholders(ids)
		f.and(column+" NOT IN "+list, args...)
	}
}

func (r *receiver) expandPrivacy(ctx context.Context, rules []privacyRule) map[string]string {
	expanded := map[string]string{}
	for _, rule := range rules {
		add := func(id string) {
			if id != "" && privacyRank[rule.Mode] > privacyRank[expanded[id]] {
				expanded[id] = rule.Mode
			}
		}
		for _, id := range append([]string{rule.ChatID}, rule.Aliases...) {
			add(id)
			if jid, err := types.ParseJID(id); err == nil && isDirectJID(jid) {
				if alt, err := r.altJID(ctx, jid.ToNonAD()); err == nil && !alt.IsEmpty() {
					add(alt.ToNonAD().String())
				}
			}
		}
	}
	return expanded
}

func (r *receiver) loadPrivacy(ctx context.Context, path string) error {
	rules, err := loadPrivacyRules(path)
	if err == nil {
		r.applyPrivacy(ctx, rules)
	}
	return err
}

func (r *receiver) reloadPrivacy(ctx context.Context) {
	if r.privacyPath != "" && r.loadPrivacy(ctx, r.privacyPath) != nil {
		log.Print("Chat privacy rules were not reloaded; the previous rules are still in use")
	}
}

// refreshPrivacy is for when WhatsApp may have taught the device a new ID.
func (r *receiver) refreshPrivacy(ctx context.Context) {
	r.applyPrivacy(ctx, r.index.privacy.current())
}

func (r *receiver) applyPrivacy(ctx context.Context, rules []privacyRule) {
	r.index.privacy.set(rules, r.expandPrivacy(ctx, rules))
	if r.index.purge(ctx, r.index.privacy.ids(modeHidden), true) != nil {
		log.Print("Chat privacy purge failed; a hidden chat's stored rows may remain")
	}
	if r.index.purge(ctx, r.index.privacy.ids(modeSendOnly), false) != nil {
		log.Print("Chat privacy purge failed; a send-only chat's stored rows may remain")
	}
}

// mode also matches the chat's other IDs. A rule found only that way is expanded and purged at once.
func (r *receiver) mode(ctx context.Context, chatID string) string {
	mode := r.index.privacy.lookup(chatID)
	if mode != modeVisible {
		return mode
	}
	if jid, err := types.ParseJID(chatID); err == nil {
		for _, alias := range r.contactAliases(ctx, jid) {
			if found := r.index.privacy.lookup(alias.String()); privacyRank[found] > privacyRank[mode] {
				mode = found
			}
		}
	}
	if _, known := r.index.privacy.find(chatID); mode != modeVisible && !known {
		r.refreshPrivacy(ctx)
	}
	return mode
}
