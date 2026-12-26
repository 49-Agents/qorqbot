package main

import (
	"cmp"
	"context"

	"go.mau.fi/whatsmeow/types"
)

func isDirectJID(jid types.JID) bool {
	return jid.Server == types.DefaultUserServer || jid.Server == types.HiddenUserServer
}

func isChatJID(jid types.JID) bool { return isDirectJID(jid) || jid.Server == types.GroupServer }

// altJID reads the local store only; the zero JID means none is known.
func (r *receiver) altJID(ctx context.Context, jid types.JID) (types.JID, error) {
	if r.client == nil || r.client.Store == nil || r.client.Store.LIDs == nil {
		return types.JID{}, nil
	}
	return r.client.Store.GetAltJID(ctx, jid)
}

// contactAliases lists a direct chat's IDs, the phone-number one first so its contact name wins.
func (r *receiver) contactAliases(ctx context.Context, jid types.JID) []types.JID {
	if jid = jid.ToNonAD(); !isDirectJID(jid) {
		return nil
	}
	alt, err := r.altJID(ctx, jid)
	switch {
	case err != nil:
		r.failed(contactLookup)
		return nil
	case alt.IsEmpty() || alt.ToNonAD() == jid:
		return []types.JID{jid}
	case jid.Server == types.HiddenUserServer:
		return []types.JID{alt.ToNonAD(), jid}
	}
	return []types.JID{jid, alt.ToNonAD()}
}

func (r *receiver) contactName(ctx context.Context, aliases []types.JID, fallback string) string {
	if len(aliases) == 0 {
		return ""
	}
	if r.client == nil || r.client.Store == nil || r.client.Store.Contacts == nil {
		return fallback
	}
	var first, push, business string
	for _, jid := range aliases {
		c, err := r.client.Store.Contacts.GetContact(ctx, jid)
		if err != nil {
			r.failed(contactLookup)
			return ""
		}
		if c.FullName != "" {
			return c.FullName
		}
		first, push, business = cmp.Or(first, c.FirstName), cmp.Or(push, c.PushName), cmp.Or(business, c.BusinessName)
	}
	return cmp.Or(first, push, business, fallback)
}

func (r *receiver) refreshContact(ctx context.Context, jid types.JID) {
	aliases := r.contactAliases(ctx, jid)
	name := r.contactName(ctx, aliases, "")
	for _, alias := range aliases {
		if r.index.renameChat(ctx, alias.String(), name) != nil {
			r.failed(chatStore)
		}
	}
}

func (r *receiver) refreshContactNames(ctx context.Context) {
	for after := ""; ; {
		page, err := r.index.chats(ctx, "", after, 0, 100)
		if err != nil {
			r.failed(chatStore)
			return
		}
		for _, c := range page.Chats {
			if ctx.Err() != nil {
				return
			}
			if jid, err := types.ParseJID(c.ID); err == nil {
				r.refreshContact(ctx, jid)
			}
		}
		if after = page.Next; after == "" {
			return
		}
	}
}
