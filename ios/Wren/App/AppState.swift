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
    /// Set when a notification is tapped, so the app opens that room.
    var openRoomID: Int?
    /// Set by the alert's Listen button: open that room and start listening.
    var listenRoomID: Int?

    private let client = HubClient.shared
    private var pushToken: String?

    // MARK: start-up

    func start() async {
        // Google sign-in reads its client ID (GIDClientID) from Info.plist.
        if let restored = try? await GIDSignIn.sharedInstance.restorePreviousSignIn() {
            googleEmail = restored.profile?.email
        }
        if googleEmail == nil {
            phase = .signedOut
        } else if client.isPaired {
            phase = .ready
            await refresh()
        } else {
            phase = .needHub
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
        user = nil; hub = nil; rooms = []; nodes = []; googleEmail = nil
        phase = .signedOut
    }

    // MARK: pairing

    /// Pair with a hub found on the home network (or by address).
    func pair(with base: URL, invite: String?) async -> Bool {
        do {
            let token = try await googleIDToken()
            let resp = try await client.login(idToken: token, invite: invite, base: base)
            client.localURL = base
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
            if let remote = h.remoteUrl, let url = URL(string: remote) { client.remoteURL = url }
            if let pushToken { await sendPushToken(pushToken) }
        } catch let e as HubError where e.status == 401 {
            // Session expired: sign in to the hub again quietly if we can.
            if let base = client.localURL ?? client.remoteURL, await pair(with: base, invite: nil) { return }
            unpair()
        } catch {
            errorMessage = error.localizedDescription
        }
    }

    /// Light refresh for the home screen's live status.
    func refreshRooms() async {
        guard phase == .ready, let r = try? await client.rooms() else { return }
        if r != rooms { rooms = r }
    }

    func snooze(room: Int, minutes: Int) async {
        await run {
            let _: AlertPrefs = try await client.call("POST", "rooms/\(room)/snooze", query: ["minutes": String(minutes)])
        }
    }

    func run(_ work: () async throws -> Void) async {
        do { try await work() } catch { errorMessage = error.localizedDescription }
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
