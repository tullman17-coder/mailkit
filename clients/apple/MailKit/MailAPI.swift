import AuthenticationServices
import Foundation
import Observation
import Security
#if os(iOS)
import BackgroundTasks
#endif

private final class NoRedirects: NSObject, URLSessionTaskDelegate, @unchecked Sendable {
    func urlSession(_ session: URLSession, task: URLSessionTask, willPerformHTTPRedirection response: HTTPURLResponse,
                    newRequest request: URLRequest, completionHandler: @escaping (URLRequest?) -> Void) {
        completionHandler(nil)
    }
}

struct MailAPI {
    let base: URL
    let token: String
    private static let session = URLSession(configuration: .ephemeral, delegate: NoRedirects(), delegateQueue: nil)

    func request<T: Decodable>(_ path: [String], query: [String: String] = [:], method: String = "GET",
                               body: [String: Any]? = nil) async throws -> T {
        let url = path.reduce(base.appendingPathComponent("v1")) { $0.appendingPathComponent($1) }
        var components = URLComponents(url: url, resolvingAgainstBaseURL: false)!
        components.queryItems = query.isEmpty ? nil : query.sorted { $0.key < $1.key }.map { URLQueryItem(name: $0.key, value: $0.value) }
        var request = URLRequest(url: components.url!)
        request.httpMethod = method
        request.timeoutInterval = 90
        request.setValue("Bearer \(token)", forHTTPHeaderField: "Authorization")
        request.setValue("application/json", forHTTPHeaderField: "Accept")
        if let body {
            request.setValue("application/json", forHTTPHeaderField: "Content-Type")
            request.httpBody = try JSONSerialization.data(withJSONObject: body)
        }
        let (data, response) = try await Self.session.data(for: request)
        guard let http = response as? HTTPURLResponse else { throw MailError(message: "The engine did not return an HTTP response.") }
        guard let envelope = try? JSONSerialization.jsonObject(with: data) as? [String: Any],
              envelope["schema"] as? String == "mailkit.response.v1" else {
            throw MailError(message: "This address did not return the MailKit API (HTTP \(http.statusCode)).")
        }
        guard (200..<300).contains(http.statusCode), envelope["ok"] as? Bool == true else {
            let reason = (envelope["error"] as? [String: Any])?["message"] as? String
            throw MailError(message: reason == "invalid token" ? "The engine rejected this token. Check your connection settings." : reason ?? "The engine could not complete the request.")
        }
        let payload = try JSONSerialization.data(withJSONObject: envelope["data"] ?? NSNull(), options: [.fragmentsAllowed])
        return try JSONDecoder().decode(T.self, from: payload)
    }
}

private struct Ignored: Decodable {}
struct AccountConnectionTest: Decodable {
    let imap, smtp: Bool?
    var summary: String {
        imap == true && smtp == true
            ? "Incoming and outgoing authentication succeeded. No email was sent."
            : "The engine completed its check, but did not confirm both IMAP and SMTP authentication. Update the engine to verify both connections. No email was sent."
    }
}
private struct SavedConnection: Codable { let url, token: String }

/// The last account tab and mailbox, so a cold launch reopens the same place. Holds identifiers only, never mail.
enum LastLocation {
    private static let accountKey = "mailkit.lastAccount", folderKey = "mailkit.lastFolder"
    static func read(_ defaults: UserDefaults = .standard) -> (account: String?, folder: String?) {
        (defaults.string(forKey: accountKey), defaults.string(forKey: folderKey))
    }
    static func save(account: String, folder: String?, _ defaults: UserDefaults = .standard) {
        defaults.set(account, forKey: accountKey)
        if let folder { defaults.set(folder, forKey: folderKey) } else { defaults.removeObject(forKey: folderKey) }
    }
    static func clear(_ defaults: UserDefaults = .standard) {
        defaults.removeObject(forKey: accountKey); defaults.removeObject(forKey: folderKey)
    }
}

@MainActor
private enum ConnectionKeychain {
    static let query: [String: Any] = [kSecClass as String: kSecClassGenericPassword,
        kSecAttrService as String: "org.zermo.mailkit.connection", kSecAttrAccount as String: "engine"]
    #if DEBUG
    /// Debug verification launches only; never compiled into Release or TestFlight builds. When both
    /// variables are set, the session comes from the environment and the Keychain is neither read nor written.
    static var verification: SavedConnection? {
        let env = ProcessInfo.processInfo.environment
        guard let url = env["MAILKIT_VERIFY_ENGINE_URL"], let token = env["MAILKIT_VERIFY_ENGINE_TOKEN"] else { return nil }
        return SavedConnection(url: url, token: token)
    }
    #endif

    static func read() -> SavedConnection? {
        #if DEBUG
        if let verification { return verification }
        #endif
        var value: CFTypeRef?
        let status = SecItemCopyMatching((query.merging([kSecReturnData as String: true]) { _, new in new }) as CFDictionary, &value)
        guard status == errSecSuccess, let data = value as? Data else { return nil }
        return try? JSONDecoder().decode(SavedConnection.self, from: data)
    }
    static func save(_ connection: SavedConnection) throws {
        #if DEBUG
        if verification != nil { return }
        #endif
        let data = try JSONEncoder().encode(connection)
        #if os(iOS)
        let accessibility = kSecAttrAccessibleAfterFirstUnlockThisDeviceOnly
        #else
        let accessibility = kSecAttrAccessibleWhenUnlockedThisDeviceOnly
        #endif
        let attrs: [String: Any] = [kSecValueData as String: data, kSecAttrAccessible as String: accessibility]
        var status = SecItemUpdate(query as CFDictionary, attrs as CFDictionary)
        if status == errSecItemNotFound { status = SecItemAdd(query.merging(attrs) { _, new in new } as CFDictionary, nil) }
        guard status == errSecSuccess else { throw MailError(message: "Could not save the connection in Keychain (\(status)).") }
    }
    static func delete() throws {
        #if DEBUG
        if verification != nil { return }
        #endif
        let status = SecItemDelete(query as CFDictionary)
        guard status == errSecSuccess || status == errSecItemNotFound else { throw MailError(message: "Could not remove the connection from Keychain (\(status)).") }
    }
}

#if os(iOS)
enum MailBackgroundEngine {
    static let taskIdentifier = "org.zermo.mailkit.engine-refresh"
    private static let refreshDelay: TimeInterval = 15 * 60

    @MainActor
    static func register() {
        BGTaskScheduler.shared.register(forTaskWithIdentifier: taskIdentifier, using: .main) { task in
            MainActor.assumeIsolated {
                guard let refreshTask = task as? BGAppRefreshTask else {
                    task.setTaskCompleted(success: false)
                    return
                }
                handle(refreshTask)
            }
        }
    }

    @MainActor
    static func scheduleIfNeeded() {
        guard ConnectionKeychain.read() != nil else { return }
        let request = BGAppRefreshTaskRequest(identifier: taskIdentifier)
        request.earliestBeginDate = Date(timeIntervalSinceNow: refreshDelay)
        try? BGTaskScheduler.shared.submit(request)
    }

    @MainActor
    static func cancel() {
        BGTaskScheduler.shared.cancel(taskRequestWithIdentifier: taskIdentifier)
    }

    @MainActor
    private static func handle(_ task: BGAppRefreshTask) {
        let work = Task { @MainActor in
            guard let connection = ConnectionKeychain.read() else { return true }
            scheduleIfNeeded()
            do {
                let api = MailAPI(base: try EngineAddress.parse(connection.url), token: connection.token)
                let _: [MailAccount] = try await api.request(["accounts"])
                return true
            } catch {
                return false
            }
        }
        task.expirationHandler = { work.cancel() }
        Task { @MainActor in task.setTaskCompleted(success: await work.value) }
    }
}
#endif

@MainActor
@Observable
final class MailStore {
    var accounts: [MailAccount] = []
    var mailboxes: [MailFolder] = []
    var messages: [MailMessage] = []
    var selectedAccount: MailAccount?
    var selectedFolder: MailFolder?
    var selectedMessage: MailMessage?
    var isConnected = false
    var busy = false
    /// Navigation loads in flight. They never block the interface: a newer selection supersedes them.
    var loads = 0
    var isLoading: Bool { busy || loads > 0 }
    var error: String?
    var engineURL = ""
    var apiToken = ""
    var searchText = ""
    var messageFilter: MessageFilter = .all
    private var api: MailAPI?
    private var generation = UUID()
    private var messageRequest = UUID()
    private let webAuth = BrowserSignIn()
    // Last-seen data, shown instantly while the engine is asked for fresh copies. Memory only.
    private var folderCache: [String: [MailFolder]] = [:]
    private var listCache: [String: [MailMessage]] = [:]
    private var bodyCache: [String: MailMessage] = [:]
    private var bodyOrder: [String] = []
    private static let bodyCacheLimit = 60

    init() {
        if let saved = ConnectionKeychain.read() {
            engineURL = saved.url
            apiToken = saved.token
            #if os(iOS)
            try? ConnectionKeychain.save(saved)
            #endif
        }
    }

    func perform(_ operation: @escaping @MainActor () async throws -> Void) {
        guard !busy else { return }
        busy = true
        error = nil
        Task { @MainActor in
            defer { busy = false }
            do { try await operation() }
            catch is CancellationError { }
            catch { self.error = error.localizedDescription }
        }
    }

    /// Run a selection or load without the busy gate, so a click is never ignored while mail is loading.
    func navigate(_ operation: @escaping @MainActor () async throws -> Void) {
        loads += 1
        Task { @MainActor in
            defer { loads -= 1 }
            do { try await operation() }
            catch is CancellationError { }
            catch { self.error = error.localizedDescription }
        }
    }

    private func listKey(_ account: String, _ folder: String, _ filter: MessageFilter) -> String { "\(account)\u{1F}\(folder)\u{1F}\(filter.rawValue)" }

    private func remember(_ message: MailMessage) {
        bodyCache[message.id] = message
        bodyOrder.removeAll { $0 == message.id }
        bodyOrder.append(message.id)
        if bodyOrder.count > Self.bodyCacheLimit { bodyCache[bodyOrder.removeFirst()] = nil }
    }

    private func clearCaches() {
        folderCache = [:]; listCache = [:]; bodyCache = [:]; bodyOrder = []
    }

    private func client() throws -> MailAPI {
        guard let api else { throw MailError(message: "Connect to your MailKit engine first.") }
        return api
    }

    func connect(url: String, token: String) async throws {
        let base = try EngineAddress.parse(url)
        let token = token.trimmingCharacters(in: .whitespacesAndNewlines)
        guard !token.isEmpty, !token.contains(where: { $0.isWhitespace || $0.isNewline }) else {
            throw MailError(message: "Enter the bearer token from your engine.")
        }
        let candidate = MailAPI(base: base, token: token)
        let accounts: [MailAccount] = try await candidate.request(["accounts"])
        try ConnectionKeychain.save(SavedConnection(url: base.absoluteString, token: token))
        generation = UUID()
        clearCaches()
        api = candidate
        engineURL = base.absoluteString
        apiToken = token
        self.accounts = accounts
        mailboxes = []; messages = []; selectedAccount = nil; selectedFolder = nil; selectedMessage = nil
        isConnected = true
        error = nil
        // Reopen where the person left off: last account tab and mailbox, else the first account's Inbox.
        let last = LastLocation.read()
        if let account = accounts.first(where: { $0.id == last.account }) ?? accounts.first {
            try await selectAccount(account, preferredFolder: account.id == last.account ? last.folder : nil)
        }
    }

    /// Launch and foreground entry point. A cold launch connects; an existing session refreshes in place
    /// so returning to the app never resets the open account, mailbox, search, or message.
    func reconnectSavedEngine() {
        guard !busy, !engineURL.isEmpty, !apiToken.isEmpty else { return }
        if isConnected, api != nil {
            perform { try await self.refresh() }
            return
        }
        let savedURL = engineURL
        let savedToken = apiToken
        perform {
            do {
                try await self.connect(url: savedURL, token: savedToken)
            } catch {
                self.api = nil
                self.isConnected = false
                throw error
            }
        }
    }

    /// Reload accounts, folders, and the visible list while keeping the current selection when it still exists.
    /// A failure leaves the session and the loaded mail on screen and reports the error.
    func refresh() async throws {
        let stamp = generation
        let rows: [MailAccount] = try await client().request(["accounts"])
        guard stamp == generation else { return }
        accounts = rows
        guard let current = selectedAccount, let account = rows.first(where: { $0.id == current.id }) else {
            if let first = rows.first { try await selectAccount(first) }
            else { selectedAccount = nil; selectedFolder = nil; selectedMessage = nil; mailboxes = []; messages = [] }
            return
        }
        selectedAccount = account
        let folders: [MailFolder] = try await client().request(["mailboxes"], query: ["account": account.id])
        guard stamp == generation, selectedAccount?.id == account.id else { return }
        mailboxes = folders.filter(\.selectable)
        folderCache[account.id] = mailboxes
        if let open = selectedFolder, let folder = mailboxes.first(where: { $0.id == open.id }) {
            selectedFolder = folder
            try await loadMessages()
        } else if let folder = mailboxes.first(where: { $0.role == "inbox" }) ?? MailFolder.railOrdered(mailboxes).first {
            try await selectFolder(folder)
        } else {
            selectedFolder = nil; selectedMessage = nil; messages = []
        }
    }

    func disconnect() {
        do { try ConnectionKeychain.delete() }
        catch { self.error = error.localizedDescription; return }
        #if os(iOS)
        MailBackgroundEngine.cancel()
        #endif
        generation = UUID()
        webAuth.cancel()
        LastLocation.clear()
        clearCaches()
        api = nil; apiToken = ""; isConnected = false
        accounts = []; mailboxes = []; messages = []
        selectedAccount = nil; selectedFolder = nil; selectedMessage = nil
    }

    func loadAccounts() async throws {
        let stamp = generation
        let rows: [MailAccount] = try await client().request(["accounts"])
        guard stamp == generation else { return }
        accounts = rows
    }

    func selectAccount(_ account: MailAccount, preferredFolder: String? = nil) async throws {
        let stamp = generation
        messageRequest = UUID()
        selectedAccount = account; selectedFolder = nil; selectedMessage = nil
        mailboxes = folderCache[account.id] ?? []; messages = []; searchText = ""
        LastLocation.save(account: account.id, folder: nil)
        // With folders cached, open the mailbox now and refresh the folder list alongside it.
        if let cached = folderCache[account.id],
           let folder = cached.first(where: { $0.name == preferredFolder }) ?? cached.first(where: { $0.role == "inbox" }) ?? MailFolder.railOrdered(cached).first {
            async let opened: Void = selectFolder(folder)
            let rows: [MailFolder] = try await client().request(["mailboxes"], query: ["account": account.id])
            if stamp == generation, selectedAccount?.id == account.id {
                mailboxes = rows.filter(\.selectable)
                folderCache[account.id] = mailboxes
            }
            try await opened
            return
        }
        let rows: [MailFolder] = try await client().request(["mailboxes"], query: ["account": account.id])
        guard stamp == generation, selectedAccount?.id == account.id else { return }
        let folders = rows.filter(\.selectable)
        mailboxes = folders
        folderCache[account.id] = folders
        guard let folder = folders.first(where: { $0.name == preferredFolder })
                ?? folders.first(where: { $0.role == "inbox" })
                ?? MailFolder.railOrdered(folders).first else { return }
        try await selectFolder(folder)
    }

    func selectFolder(_ folder: MailFolder) async throws {
        selectedFolder = folder; selectedMessage = nil; searchText = ""
        messages = selectedAccount.flatMap { listCache[listKey($0.id, folder.name, messageFilter)] } ?? []
        if let account = selectedAccount { LastLocation.save(account: account.id, folder: folder.name) }
        try await loadMessages()
    }

    func loadMessages() async throws {
        guard let account = selectedAccount, let folder = selectedFolder else { return }
        let stamp = generation
        let request = UUID()
        messageRequest = request
        let search = searchText
        let filter = messageFilter
        // ponytail: sort the latest 100 matches; add cursor pagination for older-mail browsing.
        var query = ["account": account.id, "mailbox": folder.name, "query": search, "limit": "100"]
        query.merge(filter.query) { _, new in new }
        let rows: [MailMessage] = try await client().request(["messages"], query: query)
        guard stamp == generation, request == messageRequest,
              selectedAccount?.id == account.id, selectedFolder?.id == folder.id,
              search == searchText, filter == messageFilter else { return }
        messages = rows
        if search.isEmpty { listCache[listKey(account.id, folder.name, filter)] = rows }
        if let selected = selectedMessage, !rows.contains(where: { $0.id == selected.id }) {
            selectedMessage = nil
        }
    }

    func setMessageFilter(_ filter: MessageFilter) async throws {
        messageFilter = filter
        selectedMessage = nil
        messages = selectedAccount.flatMap { account in selectedFolder.flatMap { listCache[listKey(account.id, $0.name, filter)] } } ?? []
        try await loadMessages()
    }

    func openMessage(_ message: MailMessage) async throws {
        let stamp = generation
        if let cached = bodyCache[message.id], cached.flagged == message.flagged, cached.unread == message.unread {
            selectedMessage = cached
            return
        }
        selectedMessage = message
        let full: MailMessage = try await client().request(["messages", message.id], query: ["account": message.accountID, "mailbox": message.mailbox])
        guard stamp == generation else { return }
        remember(full)
        guard selectedMessage?.id == message.id else { return }
        selectedMessage = full
    }

    func mutateMessage(_ message: MailMessage, action: String, mailbox: String? = nil) async throws {
        guard ["read", "unread", "flag", "unflag", "move"].contains(action) else { throw MailError(message: "Unsupported message action.") }
        var body: [String: Any] = ["native_id": message.nativeID]
        if let mailbox { body["mailbox"] = mailbox }
        let _: Ignored = try await client().request(["messages", message.id, action], query: ["account": message.accountID, "mailbox": message.mailbox], method: "POST", body: body)
        bodyCache[message.id] = nil
        if action == "move" { selectedMessage = nil }
        try await loadMessages()
        if selectedMessage?.id == message.id, let updated = messages.first(where: { $0.id == message.id }) { try await openMessage(updated) }
    }

    func send(accountID: String, to: String, subject: String, text: String, replyTo: String? = nil) async throws {
        let recipients = to.split(separator: ",").map { $0.trimmingCharacters(in: .whitespacesAndNewlines) }
        guard !recipients.isEmpty, recipients.allSatisfy({ $0.contains("@") && !$0.contains("\n") && !$0.contains("\r") }) else {
            throw MailError(message: "Enter a valid recipient address. Separate multiple addresses with commas.")
        }
        var body: [String: Any] = ["account": accountID, "to": recipients, "subject": subject, "text": text]
        if let replyTo { body["id"] = replyTo }
        // SMTP sends are never automatically retried: a lost response can mean delivery succeeded.
        let _: Ignored = try await client().request([replyTo == nil ? "send" : "reply"], method: "POST", body: body)
    }

    func addAccount(_ form: AccountForm) async throws {
        let api = try client()
        let stamp = generation
        let added: MailAccount
        if form.preset.requiresOAuth {
            let clientID = form.clientID.trimmingCharacters(in: .whitespacesAndNewlines)
            guard !clientID.isEmpty else { throw MailError(message: "Configure the provider's registered OAuth client ID first.") }
            let scheme = form.providerID == "gmail" ? clientID.split(separator: ".").reversed().joined(separator: ".") : "org.zermo.mailkit"
            let redirect = form.providerID == "gmail" ? "\(scheme):/oauthredirect" : "\(scheme)://oauth/callback"
            struct Start: Decodable { let authorization_url, state: String }
            let start: Start = try await api.request(["oauth", "begin"], method: "POST", body: ["address": form.address.trimmingCharacters(in: .whitespacesAndNewlines), "name": form.name, "provider": form.providerID == "gmail" ? "gmail" : "graph", "client_id": clientID, "redirect_uri": redirect])
            guard let url = URL(string: start.authorization_url), url.scheme == "https",
                  ["accounts.google.com", "login.microsoftonline.com"].contains(url.host ?? "") else {
                throw MailError(message: "The engine returned an unexpected sign-in address.")
            }
            let callback = try await webAuth.signIn(url: url, scheme: scheme)
            guard stamp == generation else { throw CancellationError() }
            added = try await api.request(["oauth", "complete"], method: "POST", body: ["state": start.state, "callback_url": callback.absoluteString])
        } else {
            guard !form.password.isEmpty else { throw MailError(message: "Enter your provider's app password or mailbox password.") }
            let _: Ignored = try await api.request(["accounts", "validate"], method: "POST", body: form.body)
            guard stamp == generation else { throw CancellationError() }
            added = try await api.request(["accounts"], method: "POST", body: form.body)
        }
        try await loadAccounts()
        // Open the new account so it is obvious the add worked.
        if let account = accounts.first(where: { $0.id == added.id }) { navigate { try await self.selectAccount(account) } }
    }

    func testAccount(_ account: MailAccount) async throws -> String {
        let result: AccountConnectionTest = try await client().request(["accounts", account.id, "test"], method: "POST", body: [:])
        return result.summary
    }
    func removeAccount(_ account: MailAccount) async throws {
        let _: Ignored = try await client().request(["accounts", account.id], method: "DELETE")
        if selectedAccount?.id == account.id { selectedAccount = nil; selectedFolder = nil; selectedMessage = nil; mailboxes = []; messages = [] }
        try await loadAccounts()
    }
    func loadRules() async throws -> [MailRule] { try await client().request(["rules"]) }
    func addRule(name: String, subject: String, tag: String, move: String, accountID: String) async throws {
        guard !name.isEmpty, !subject.isEmpty, !accountID.isEmpty, !tag.isEmpty || !move.isEmpty else {
            throw MailError(message: "Choose an account, name, subject match, and at least one action.")
        }
        var actions: [String: Any] = [:]
        if !tag.isEmpty { actions["tag"] = [tag] }
        if !move.isEmpty { actions["move"] = move }
        let _: Ignored = try await client().request(["rules"], method: "POST", body: ["name": name, "match": ["account": [accountID], "subject_contains": [subject]], "actions": actions])
    }
    func removeRule(_ rule: MailRule) async throws {
        let _: Ignored = try await client().request(["rules", rule.id], method: "DELETE")
    }
}

@MainActor
private final class BrowserSignIn: NSObject, ASWebAuthenticationPresentationContextProviding {
    private var session: ASWebAuthenticationSession?
    func signIn(url: URL, scheme: String) async throws -> URL {
        try await withCheckedThrowingContinuation { continuation in
            let auth = ASWebAuthenticationSession(url: url, callbackURLScheme: scheme) { callback, error in
                if let callback { continuation.resume(returning: callback) }
                else { continuation.resume(throwing: error ?? MailError(message: "Sign-in was cancelled.")) }
            }
            auth.presentationContextProvider = self
            auth.prefersEphemeralWebBrowserSession = true
            session = auth
            if !auth.start() { session = nil; continuation.resume(throwing: MailError(message: "Could not open the system sign-in browser.")) }
        }
    }
    func cancel() { session?.cancel(); session = nil }
    func presentationAnchor(for session: ASWebAuthenticationSession) -> ASPresentationAnchor {
        #if os(macOS)
        return NSApplication.shared.keyWindow ?? ASPresentationAnchor()
        #else
        return UIApplication.shared.connectedScenes.compactMap { $0 as? UIWindowScene }.flatMap(\.windows).first(where: \.isKeyWindow) ?? ASPresentationAnchor()
        #endif
    }
}
