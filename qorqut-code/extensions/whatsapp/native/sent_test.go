package main

import (
    "context"
    "testing"

    "go.mau.fi/whatsmeow"
)

func TestSentFiltersOrderAndCopies(t *testing.T) {
    idx := testIndex(t)
    ctx := context.Background()
    first, second := "15550000081@s.whatsapp.net", "15550000082@s.whatsapp.net"
    messages := []message{
        {ChatID:first, ID:"OLD", FromMe:true, SentAt:10, Kind:"text", Text:"hello", State:"active", Source:"live", version:10000},
        {ChatID:second, ID:"FILE2", FromMe:true, SentAt:30, Kind:"image", Text:"caption", State:"active", Source:"live", version:30000,
            media:&mediaDetails{Kind:"image", MimeType:"image/jpeg", FileLength:12, MediaType:string(whatsmeow.MediaImage), DirectPath:"/v/test", MediaKey:testKey, FileEncSHA256:testEncSum, FileSHA256:testSum}},
        {ChatID:first, ID:"FILE1", FromMe:true, SentAt:20, Kind:"image", Text:"caption", State:"active", Source:"live", version:20000,
            media:&mediaDetails{Kind:"image", MimeType:"image/jpeg", FileLength:12, MediaType:string(whatsmeow.MediaImage), DirectPath:"/v/test", MediaKey:testKey, FileEncSHA256:testEncSum, FileSHA256:testSum}},
        {ChatID:first, ID:"IN", FromMe:false, SentAt:40, Kind:"text", Text:"hello", State:"active", Source:"live", version:40000},
    }
    for _,m := range messages { if err:=idx.put(ctx,m); err!=nil { t.Fatal(err) } }
    page,err:=idx.sent(ctx,"","","","","",0,5); if err!=nil { t.Fatal(err) }
    got:=page["messages"].([]sentMessage)
    if len(got)!=3 || got[0].ID!="FILE2" || got[1].ID!="FILE1" || got[2].ID!="OLD" { t.Fatalf("order/outbound: %+v",got) }
    if !got[0].CanOpen || len(got[0].Copies)!=1 || got[0].Copies[0].MessageID!="FILE1" { t.Fatalf("copies: %+v",got[0]) }
    for _,filter:=range []struct{chat,query,kind string}{{first,"caption","image"},{first,"hello","text"}} {
        page,err=idx.sent(ctx,filter.chat,filter.query,filter.kind,"","",0,5); if err!=nil { t.Fatal(err) }
        if len(page["messages"].([]sentMessage))!=1 { t.Fatalf("filters %+v: %+v",filter,page) }
    }
    idx.privacy.set([]privacyRule{{ChatID:first,Mode:modeHidden}},map[string]string{first:modeHidden})
    page,err=idx.sent(ctx,"","","","","",0,5); if err!=nil { t.Fatal(err) }
    got=page["messages"].([]sentMessage)
    if len(got)!=1 || got[0].ID!="FILE2" || len(got[0].Copies)!=0 { t.Fatalf("privacy: %+v",got) }
}
