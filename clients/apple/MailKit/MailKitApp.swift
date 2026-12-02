import SwiftUI

@main
struct MailKitApp: App {
    @State private var store = MailStore()

    init() {
        #if os(iOS)
        MailBackgroundEngine.register()
        #endif
    }

    var body: some Scene {
        #if os(macOS)
        // Open roomy enough for the folder sidebar, account tabs, and a readable list without resizing.
        mailWindow.defaultSize(width: 1180, height: 780)
        #else
        mailWindow
        #endif
    }

    private var mailWindow: some Scene {
        WindowGroup {
            MailRootView()
                .environment(store)
                .tint(Color(red: 0.60, green: 0.39, blue: 0.12))
        }
    }
}
