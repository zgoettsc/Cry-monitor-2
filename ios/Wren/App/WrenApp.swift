import GoogleSignIn
import SwiftUI
import UserNotifications

@main
struct WrenApp: App {
    @UIApplicationDelegateAdaptor(AppDelegate.self) private var delegate
    @State private var state = AppState()

    var body: some Scene {
        WindowGroup {
            RootView()
                .environment(state)
                .preferredColorScheme(.dark)
                .tint(Theme.teal)
                .task {
                    delegate.state = state
                    await state.start()
                }
                .onOpenURL { url in _ = GIDSignIn.sharedInstance.handle(url) }
        }
    }
}

final class AppDelegate: NSObject, UIApplicationDelegate, UNUserNotificationCenterDelegate {
    weak var state: AppState?

    func application(_ application: UIApplication,
                     didFinishLaunchingWithOptions launchOptions: [UIApplication.LaunchOptionsKey: Any]? = nil) -> Bool {
        UNUserNotificationCenter.current().delegate = self
        // Buttons shown when an alert is pressed and held on the lock screen.
        let listen = UNNotificationAction(identifier: "LISTEN", title: "Listen", options: [.foreground])
        let snooze = UNNotificationAction(identifier: "SNOOZE_15", title: "Snooze 15 min", options: [])
        let notCry = UNNotificationAction(identifier: "NOT_A_CRY", title: "Not a cry", options: [])
        UNUserNotificationCenter.current().setNotificationCategories([
            UNNotificationCategory(identifier: "WREN_ALERT", actions: [listen, snooze, notCry],
                                   intentIdentifiers: [], options: []),
        ])
        // Already allowed on an earlier launch? Make sure we have a current token.
        UNUserNotificationCenter.current().getNotificationSettings { settings in
            if settings.authorizationStatus == .authorized {
                DispatchQueue.main.async { application.registerForRemoteNotifications() }
            }
        }
        return true
    }

    func application(_ application: UIApplication,
                     didRegisterForRemoteNotificationsWithDeviceToken deviceToken: Data) {
        state?.didRegisterForPush(token: deviceToken)
    }

    // Show alerts even while the app is open.
    func userNotificationCenter(_ center: UNUserNotificationCenter, willPresent notification: UNNotification,
                                withCompletionHandler completionHandler: @escaping (UNNotificationPresentationOptions) -> Void) {
        completionHandler([.banner, .sound, .list])
    }

    // Tapping an alert opens that room; its buttons act without opening the app.
    func userNotificationCenter(_ center: UNUserNotificationCenter, didReceive response: UNNotificationResponse,
                                withCompletionHandler completionHandler: @escaping () -> Void) {
        let info = response.notification.request.content.userInfo
        let room = info["room_id"] as? Int ?? 0
        let event = info["event_id"] as? Int ?? 0
        switch response.actionIdentifier {
        case "LISTEN":
            if room > 0 { DispatchQueue.main.async { self.state?.listenRoomID = room } }
            completionHandler()
        case "SNOOZE_15":
            Task {
                if room > 0 {
                    let _: AlertPrefs? = try? await HubClient.shared.call("POST", "rooms/\(room)/snooze",
                                                                         query: ["minutes": "15"])
                }
                completionHandler()
            }
        case "NOT_A_CRY":
            Task {
                if event > 0 {
                    let _: SoundEvent? = try? await HubClient.shared.call("POST", "events/\(event)/not-alert")
                }
                completionHandler()
            }
        default:
            if room > 0 { DispatchQueue.main.async { self.state?.openRoomID = room } }
            completionHandler()
        }
    }
}

struct RootView: View {
    @Environment(AppState.self) private var state

    var body: some View {
        Group {
            switch state.phase {
            case .loading:
                ProgressView()
            case .signedOut:
                SignInView()
            case .needHub:
                FindHubView()
            case .ready:
                HomeView()
            }
        }
        .alert("Something went wrong", isPresented: Binding(
            get: { state.errorMessage != nil },
            set: { if !$0 { state.errorMessage = nil } })) {
            Button("OK", role: .cancel) {}
        } message: {
            Text(state.errorMessage ?? "")
        }
    }
}
