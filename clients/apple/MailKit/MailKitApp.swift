import SwiftUI

@main
struct MailKitApp: App {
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
            MailWindow()
        }
    }
}

/// One mail window. Each window keeps its own store, so side-by-side windows (iPad, the
/// iPhone Duo inner display, Mac) can show different accounts, folders and messages.
private struct MailWindow: View {
    @State private var store = MailStore()

    var body: some View {
        MailRootView()
            .environment(store)
            .tint(Color(red: 0.60, green: 0.39, blue: 0.12))
    }
}
