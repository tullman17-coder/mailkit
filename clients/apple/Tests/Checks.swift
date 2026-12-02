import Foundation

@main
struct Checks {
    static func main() async throws {
        for value in ["https://mail.example.com", "https://mail.example.com:8443/", "http://127.0.0.1:8765", "http://localhost:8765", "http://[::1]:8765"] {
            _ = try EngineAddress.parse(value)
        }
        for value in ["http://mail.example.com", "file:///etc/passwd", "https://user:secret@mail.example.com", "https://mail.example.com/v1", "https://mail.example.com?token=secret", "https://mail.example.com#x", "", "http://localhost.evil.example"] {
            do { _ = try EngineAddress.parse(value); fatalError("Accepted unsafe engine URL: \(value)") }
            catch is MailError { }
        }
        assert(ProviderPreset.all.count == 11)
        assert(Set(ProviderPreset.all.map(\.id)).count == 11)
        for preset in ProviderPreset.all {
            var form = AccountForm()
            form.password = "previous provider secret"
            form.apply(preset)
            assert(form.password.isEmpty)
            let incoming = form.body["imap"] as! [String: Any]
            let outgoing = form.body["smtp"] as! [String: Any]
            assert(incoming["tls"] as! Bool != incoming["starttls"] as! Bool)
            assert(outgoing["tls"] as! Bool != outgoing["starttls"] as! Bool)
        }
        var gmailForm = AccountForm()
        gmailForm.apply(ProviderPreset.all.first { $0.id == "gmail" }!)
        assert(!gmailForm.preset.requiresOAuth, "Gmail accounts are added with an app password")
        assert(gmailForm.body["provider"] as? String == "gmail" && gmailForm.body["auth"] as? String == "app_password")
        assert((gmailForm.body["imap"] as! [String: Any])["host"] as? String == "imap.gmail.com")
        let fixture = #"{"id":"m1","account_id":"work","native_id":"42","mailbox":"INBOX","subject":"Example","date":"2026-09-10T12:00:00Z","snippet":"Body","from":[{"address":"sender@example.com","name":"Sender"}],"to":[],"reply_to":[],"unread":true,"flagged":false,"has_attachments":false,"body_text":"Body","body_html":null}"#
        let message = try JSONDecoder().decode(MailMessage.self, from: Data(fixture.utf8))
        assert(message.accountID == "work" && message.nativeID == "42" && message.bodyText == "Body")
        assert(message.from.first?.display == "Sender <sender@example.com>")
        var richFixture = try JSONSerialization.jsonObject(with: Data(fixture.utf8)) as! [String: Any]
        richFixture["body_text"] = "Plain text fallback"
        richFixture["body_html"] = "<p style=\"color: rebeccapurple\">Styled sender mail</p>"
        let richMessage = try JSONDecoder().decode(MailMessage.self, from: JSONSerialization.data(withJSONObject: richFixture))
        assert(richMessage.renderableHTML == "<p style=\"color: rebeccapurple\">Styled sender mail</p>")
        for (html, remote) in [
            ("<img src=\"https://cdn.example.com/logo.png\">", true),
            ("<IMG SRC='http://cdn.example.com/a.gif'>", true),
            ("<td background=\"https://cdn.example.com/bg.jpg\">", true),
            ("<div style=\"background-image: url( 'https://cdn.example.com/hero.jpg')\">", true),
            ("<img src=\"data:image/png;base64,AAAA\"><p>Visit https://example.com</p>", false),
            ("<img src=\"cid:logo@example\">", false)
        ] {
            richFixture["body_html"] = html
            let candidate = try JSONDecoder().decode(MailMessage.self, from: JSONSerialization.data(withJSONObject: richFixture))
            assert(candidate.hasRemoteImages == remote, html)
        }
        richFixture["body_html"] = " \n"
        let blankRichMessage = try JSONDecoder().decode(MailMessage.self, from: JSONSerialization.data(withJSONObject: richFixture))
        assert(blankRichMessage.renderableHTML == nil)
        func sample(_ uid: Int, _ date: String, sender: String = "Sender", subject: String = "Example", received: String? = nil) throws -> MailMessage {
            var value = try JSONSerialization.jsonObject(with: Data(fixture.utf8)) as! [String: Any]
            value["id"] = "m\(uid)"; value["native_id"] = String(uid); value["date"] = date
            value["from"] = [["address": "sender@example.com", "name": sender]]
            value["subject"] = subject
            value["internal_date"] = received
            return try JSONDecoder().decode(MailMessage.self, from: JSONSerialization.data(withJSONObject: value))
        }
        let rows = try [
            sample(1, "2026-09-10T10:00:00Z", sender: "Zulu", subject: "Zulu"),
            sample(2, "2026-09-10T08:00:00-04:00", sender: "alpha", subject: "alpha"),
            sample(3, "2026-09-10T13:00:00+02:00", sender: "Beta", subject: "Beta"),
            sample(4, "2026-09-10T12:00:00.250000+00:00"),
            sample(5, "invalid date"),
            sample(6, "", received: "10-Sep-2026 12:00:01 +0000"),
            sample(7, "2026-09-10T12:00:00Z")
        ]
        assert(MessageSort.newest.apply(to: rows).map(\.nativeID) == ["6", "4", "7", "2", "3", "1", "5"])
        assert(MessageSort.oldest.apply(to: rows.reversed()).map(\.nativeID) == ["1", "3", "2", "7", "4", "6", "5"])
        for order in [MessageSort.sender, .subject] {
            assert(order.apply(to: Array(rows.prefix(3))).map(\.nativeID) == ["2", "3", "1"])
        }
        assert(rows[4].timestamp == nil && rows[4].displayDate == "Unknown date")
        assert(MessageFilter.all.query.isEmpty)
        assert(MessageFilter.unread.query == ["unread": "true"])
        assert(MessageFilter.flagged.query == ["flagged": "true"])
        assert(MessageFilter.unreadAndFlagged.query == ["unread": "true", "flagged": "true"])
        let folders = try JSONDecoder().decode([MailFolder].self, from: Data(#"[{"name":"Team","role":"custom","unseen":2,"selectable":true},{"name":"All Mail","role":"archives","unseen":null,"selectable":true},{"name":"Deleted Items","role":"trash","unseen":0,"selectable":true},{"name":"Sent Mail","role":"sent","unseen":0,"selectable":true},{"name":"Junk Email","role":"junk","unseen":3,"selectable":true},{"name":"INBOX","role":"inbox","unseen":1,"selectable":true},{"name":"Drafts","role":"drafts","unseen":0,"selectable":true},{"name":"Starred","role":"saved","unseen":0,"selectable":true}]"#.utf8))
        let orderedFolders = MailFolder.railOrdered(folders)
        assert(orderedFolders.map(\.name) == ["INBOX", "Junk Email", "Deleted Items", "Sent Mail", "Drafts", "All Mail", "Starred", "Team"])
        assert(orderedFolders.map(\.railTitle) == ["Inbox", "Spam", "Deleted", "Sent", "Drafts", "All Mail", "Starred", "Team"])
        assert(MailFolder.railOrdered(folders.filter { $0.role != "inbox" }).first?.name == "Junk Email")
        // Gmail with imported folders: several share the trash and sent roles. Every entry must stay distinct.
        let gmail = try JSONDecoder().decode([MailFolder].self, from: Data(#"[{"name":"INBOX","role":"inbox","unseen":0,"selectable":true},{"name":"Trash","role":"trash","unseen":0,"selectable":true},{"name":"[Gmail]/Sent Mail","role":"sent","unseen":0,"selectable":true},{"name":"[Gmail]/Spam","role":"junk","unseen":0,"selectable":true},{"name":"[Gmail]/Trash","role":"trash","unseen":0,"selectable":true},{"name":"me@example.com/Sent","role":"sent","unseen":0,"selectable":true},{"name":"me@example.com/Trash","role":"trash","unseen":0,"selectable":true},{"name":"[Gmail]/Important","role":"custom","unseen":0,"selectable":true},{"name":"Affirm","role":"custom","unseen":0,"selectable":true}]"#.utf8))
        let gmailTitles = MailFolder.titles(gmail)
        let gmailOrdered = MailFolder.railOrdered(gmail)
        assert(gmailOrdered.map { gmailTitles[$0.id]! } == ["Inbox", "Spam", "Deleted", "Sent", "Affirm", "Important", "me@example.com/Sent", "me@example.com/Trash", "Trash"])
        assert(gmailTitles["[Gmail]/Trash"] == "Deleted" && gmailTitles["[Gmail]/Sent Mail"] == "Sent")
        assert(Set(gmailTitles.values).count == gmail.count, "Folder titles must be unique")
        // A shortened name that would collide falls back to the full server name.
        let clash = try JSONDecoder().decode([MailFolder].self, from: Data(#"[{"name":"INBOX.Trash","role":"trash","unseen":0,"selectable":true},{"name":"Trash","role":"trash","unseen":0,"selectable":true},{"name":"[Gmail]/Trash","role":"trash","unseen":0,"selectable":true}]"#.utf8))
        let clashTitles = MailFolder.titles(clash)
        assert(clashTitles == ["[Gmail]/Trash": "Deleted", "INBOX.Trash": "INBOX.Trash", "Trash": "Trash"], "\(clashTitles)")
        for (payload, verified) in [
            (#"{"ok":true,"mailboxes":["INBOX"]}"#, false),
            (#"{"ok":true,"imap":true,"smtp":false}"#, false),
            (#"{"ok":true,"smtp":true}"#, false),
            (#"{"ok":true,"imap":true,"smtp":true}"#, true)
        ] {
            let result = try JSONDecoder().decode(AccountConnectionTest.self, from: Data(payload.utf8))
            assert(result.summary.contains("authentication succeeded") == verified)
        }
        let suite = "mailkit.checks.\(UUID().uuidString)"
        let defaults = UserDefaults(suiteName: suite)!
        assert(LastLocation.read(defaults) == (nil, nil))
        LastLocation.save(account: "work", folder: "[Gmail]/All Mail", defaults)
        assert(LastLocation.read(defaults) == ("work", "[Gmail]/All Mail"))
        LastLocation.save(account: "home", folder: nil, defaults)
        assert(LastLocation.read(defaults) == ("home", nil), "Switching accounts must not reuse the previous account's mailbox")
        LastLocation.clear(defaults)
        assert(LastLocation.read(defaults) == (nil, nil))
        defaults.removePersistentDomain(forName: suite)
        if CommandLine.arguments.count > 1 {
            let api = MailAPI(base: try EngineAddress.parse(CommandLine.arguments[1]), token: "local-fixture-token")
            let accounts: [MailAccount] = try await api.request(["accounts"])
            assert(accounts.first?.id == "work@example.com")
            for route in ["provider-error", "token-error", "redirect"] {
                do {
                    let _: [MailAccount] = try await api.request([route])
                    fatalError("Accepted \(route)")
                } catch let error as MailError {
                    if route == "provider-error" { assert(error.message == "Incorrect app password") }
                    if route == "token-error" { assert(error.message.contains("engine rejected")) }
                }
            }
            let echoed: MailAccount = try await api.request(["echo", "work+test@example.com"], query: ["mailbox": "Saved & receipts/2026"], method: "POST", body: ["name": "Example"])
            assert(echoed.id == "work+test@example.com")
        }
        print("Apple checks passed: secure URLs, providers, TLS, API decoding, connection compatibility, chronological sorting, mailbox filter queries and last-location restore.")
    }
}
