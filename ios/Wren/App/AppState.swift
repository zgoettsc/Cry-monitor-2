import Foundation
import GoogleSignIn
import Observation
import UIKit
import UserNotifications

/// Everything the screens share: who is signed in, which hub, and its rooms.
@Observable
final class AppState {
    enum Phase { case loading, signedOut, needHub, ready }

    var phase: Phase = .loading
    var googleEmail: String?
    var user: User?
    var hub: HubInfo?
    var rooms: [Room] = []
    var nodes: [MonitorNode] = []
    var errorMessage: String?
    /// False while the hub can't be reached (for example away from home with
    /// remote access off). The screens then show the last known rooms.
    var hubReachable = true
    /// False until the first answer (or failure) from the hub this launch, so
    /// saved rooms are never presented as live.
    var hubChecked = false
    /// Set when a notification is tapped, so the app opens that room.
    var openRoomID: Int?
    /// Set by the alert's Listen button: open that room and start listening.
    var listenRoomID: Int?

    private let client = HubClient.shared
    private var pushToken: String?

    // MARK: start-up

    func start() async {
        // Already paired and with something to show: open straight away. The hub
        // knows this phone by its own key, so Google only needs to catch up in
        // the background. (Waiting for Google first left a spinner on a slow
        // connection.)
        loadSnapshot()
        if client.isPaired && user != nil {
            googleEmail = user?.email
            phase = .ready
            async let google: Void = restoreGoogle()
            await refresh()
            await google
            return
        }
        await restoreGoogle()
        if googleEmail == nil {
            phase = .signedOut
        } else if client.isPaired {
            phase = .ready
            await refresh()
        } else {
            phase = .needHub
        }
    }

    /// Pick up last time's Google sign-in. Reads its client ID (GIDClientID) from Info.plist.
    private func restoreGoogle() async {
        if let restored = try? await GIDSignIn.sharedInstance.restorePreviousSignIn() {
            googleEmail = restored.profile?.email
        }
    }

    // MARK: Google

    private func presenter() -> UIViewController? {
        let scene = UIApplication.shared.connectedScenes.compactMap { $0 as? UIWindowScene }.first
        var top = scene?.keyWindow?.rootViewController
        while let next = top?.presentedViewController { top = next }
        return top
    }

    func signInWithGoogle() async {
        guard let vc = presenter() else { return }
        do {
            let result = try await GIDSignIn.sharedInstance.signIn(withPresenting: vc)
            googleEmail = result.user.profile?.email
            phase = client.isPaired ? .ready : .needHub
            if client.isPaired { await refresh() }
        } catch {
            if (error as NSError).code != GIDSignInError.Code.canceled.rawValue {
                errorMessage = error.localizedDescription
            }
        }
    }

    /// A fresh Google ID token to prove who we are to the hub.
    private func googleIDToken() async throws -> String {
        if GIDSignIn.sharedInstance.currentUser == nil { await restoreGoogle() }
        guard let current = GIDSignIn.sharedInstance.currentUser else {
            throw HubError(status: 401, message: "Sign in with Google first.")
        }
        let refreshed = try await current.refreshTokensIfNeeded()
        guard let token = refreshed.idToken?.tokenString else {
            throw HubError(status: 401, message: "Google did not return a sign-in token.")
        }
        return token
    }

    func signOut() {
        AudioService.shared.stopLive()
        GIDSignIn.sharedInstance.signOut()
        client.forget()
        user = nil; hub = nil; rooms = []; nodes = []; googleEmail = nil; clearSnapshot()
        phase = .signedOut
    }

    // MARK: pairing

    /// Pair with a hub found on the home network (or by address).
    func pair(with base: URL, invite: String?) async -> Bool {
        do {
            let token = try await googleIDToken()
            let resp = try await client.login(idToken: token, invite: invite, base: base)
            client.localURL = base
            client.hubID = resp.hub.id
            if let remote = resp.hub.remoteUrl, let url = URL(string: remote) { client.remoteURL = url }
            client.token = resp.token
            user = resp.user
            hub = resp.hub
            phase = .ready
            await refresh()
            requestNotifications()
            return true
        } catch {
            errorMessage = error.localizedDescription
            return false
        }
    }

    func unpair() {
        AudioService.shared.stopLive()
        client.forget()
        user = nil; hub = nil; rooms = []; nodes = []
        clearSnapshot()
        phase = .needHub
    }

    // MARK: data

    func refresh() async {
        do {
            let u: User = try await client.call("GET", "me")
            let h: HubInfo = try await client.call("GET", "hub")
            let r = try await client.rooms()
            let n = try await client.nodes()
            user = u; hub = h; rooms = r; nodes = n
            hubReachable = true
            hubChecked = true
            saveSnapshot()
            if let remote = h.remoteUrl, let url = URL(string: remote) { client.remoteURL = url }
            client.hubID = h.id
            if let host = h.hostname, !host.isEmpty, let url = URL(string: "http://\(host).local:8000") {
                client.alternateURL = url
            }
            if let pushToken { await sendPushToken(pushToken) }
        } catch let e as HubError where e.status == 401 {
            // Session expired: sign in to the hub again quietly if we can.
            if let base = client.localURL ?? client.remoteURL, await pair(with: base, invite: nil) { return }
            unpair()
        } catch {
            // Not an error worth a pop-up when we can still show what we last knew.
            hubReachable = false
            hubChecked = true
            if user == nil { errorMessage = error.localizedDescription }
        }
    }

    // MARK: last known state

    private struct Snapshot: Codable {
        var user: User
        var hub: HubInfo
        var rooms: [Room]
        var nodes: [MonitorNode]
    }
    private static let snapshotKey = "wren.lastKnownState"

    private func saveSnapshot() {
        guard let user, let hub else { return }
        let snap = Snapshot(user: user, hub: hub, rooms: rooms, nodes: nodes)
        if let data = try? JSONEncoder().encode(snap) { UserDefaults.standard.set(data, forKey: Self.snapshotKey) }
    }

    private func loadSnapshot() {
        guard let data = UserDefaults.standard.data(forKey: Self.snapshotKey),
              let snap = try? JSONDecoder().decode(Snapshot.self, from: data) else { return }
        user = snap.user; hub = snap.hub; rooms = snap.rooms; nodes = snap.nodes
        if client.hubID == nil { client.hubID = snap.hub.id }
    }

    private func clearSnapshot() { UserDefaults.standard.removeObject(forKey: Self.snapshotKey) }

    /// Light refresh for the home screen's live status.
    func refreshRooms() async {
        guard phase == .ready else { return }
        guard let r = try? await client.rooms() else { hubReachable = false; return }
        if !hubReachable { await refresh(); return }
        if r != rooms { rooms = r }
    }

    func snooze(room: Int, minutes: Int) async {
        await run {
            let _: AlertPrefs = try await client.call("POST", "rooms/\(room)/snooze", query: ["minutes": String(minutes)])
        }
    }

    func run(_ work: () async throws -> Void) async {
        do { try await work() } catch let e as HubError where e.status == 0 {
            // The hub is out of reach. The home screen already says so; one
            // pop-up per screen on top of that is noise.
            if hubReachable || user == nil { errorMessage = e.localizedDescription }
            hubReachable = false
        } catch { errorMessage = error.localizedDescription }
    }

    // MARK: notifications

    func requestNotifications() {
        UNUserNotificationCenter.current().requestAuthorization(options: [.alert, .sound, .badge]) { granted, _ in
            guard granted else { return }
            DispatchQueue.main.async { UIApplication.shared.registerForRemoteNotifications() }
        }
    }

    func didRegisterForPush(token: Data) {
        let hex = token.map { String(format: "%02x", $0) }.joined()
        pushToken = hex
        Task { await sendPushToken(hex) }
    }

    private func sendPushToken(_ hex: String) async {
        guard client.isPaired else { return }
        #if DEBUG
        let sandbox = true
        #else
        let sandbox = false
        #endif
        let _: OKResponse? = try? await client.call("POST", "me/push",
                                                    body: ["token": hex, "platform": "ios", "sandbox": sandbox])
    }
}
