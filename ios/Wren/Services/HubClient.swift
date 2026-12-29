import Foundation

struct HubError: LocalizedError {
    var status: Int
    var message: String
    var errorDescription: String? { message }
}

/// Talks to the hub. Uses the home-network address when reachable and falls
/// back to the remote (Cloudflare) address when away.
final class HubClient {
    static let shared = HubClient()

    private let defaults = UserDefaults.standard
    private var chosenBase: URL?
    private var chosenAt = Date.distantPast

    var localURL: URL? {
        get { defaults.url(forKey: "hub.local") }
        set { defaults.set(newValue, forKey: "hub.local"); chosenBase = nil }
    }
    var remoteURL: URL? {
        get { defaults.url(forKey: "hub.remote") }
        set { defaults.set(newValue, forKey: "hub.remote"); chosenBase = nil }
    }
    /// A second home-network address for the same hub: the Pi's own name,
    /// which keeps working if the hub's announced address goes stale.
    var alternateURL: URL? {
        get { defaults.url(forKey: "hub.alternate") ?? URL(string: "http://wren.local:8000") }
        set { defaults.set(newValue, forKey: "hub.alternate"); chosenBase = nil }
    }
    /// The paired hub's id, so a different hub that happens to answer is never used.
    var hubID: String? {
        get { defaults.string(forKey: "hub.id") }
        set { defaults.set(newValue, forKey: "hub.id") }
    }
    var token: String? {
        get { Keychain.get("hub.token") }
        set { Keychain.set(newValue, for: "hub.token") }
    }
    var isPaired: Bool { token != nil && (localURL != nil || remoteURL != nil) }

    static let decoder: JSONDecoder = {
        let d = JSONDecoder()
        d.keyDecodingStrategy = .convertFromSnakeCase
        return d
    }()

    private let quick: URLSession = {
        let c = URLSessionConfiguration.ephemeral
        c.timeoutIntervalForRequest = 4
        c.waitsForConnectivity = false
        return URLSession(configuration: c)
    }()
    private let session: URLSession = {
        let c = URLSessionConfiguration.default
        c.timeoutIntervalForRequest = 20
        return URLSession(configuration: c)
    }()

    func forget() {
        token = nil
        localURL = nil
        remoteURL = nil
        defaults.removeObject(forKey: "hub.alternate")
        defaults.removeObject(forKey: "hub.id")
    }

    /// Pick the address that answers. Re-checked every minute or after a failure.
    /// The home-network addresses are tried together, so one slow or stale
    /// name does not hold up the other.
    func baseURL() async throws -> URL {
        if let chosenBase, Date().timeIntervalSince(chosenAt) < 60 { return chosenBase }
        var home: [URL] = []
        for u in [localURL, alternateURL].compactMap({ $0 }) where !home.contains(u) { home.append(u) }
        let found: URL? = await withTaskGroup(of: URL?.self) { group in
            for u in home { group.addTask { await self.answers(u) ? u : nil } }
            for await hit in group {
                if let hit { group.cancelAll(); return hit }
            }
            return nil
        }
        if let found {
            chosenBase = found
            chosenAt = Date()
            return found
        }
        if let remoteURL, await answers(remoteURL) {
            chosenBase = remoteURL
            chosenAt = Date()
            return remoteURL
        }
        throw HubError(status: 0, message: "Can't reach the hub. Check that it is plugged in and your phone is online.")
    }

    /// True when the paired hub (not some other one) answers at this address.
    private func answers(_ candidate: URL) async -> Bool {
        var req = URLRequest(url: candidate.appendingPathComponent("hub"))
        req.timeoutInterval = 4
        guard let (data, resp) = try? await quick.data(for: req),
              (resp as? HTTPURLResponse)?.statusCode == 200 else { return false }
        guard let want = hubID else { return true }
        guard let info = try? HubClient.decoder.decode(HubInfo.self, from: data) else { return false }
        return info.id == want
    }

    private func makeRequest(base: URL, method: String, path: String, query: [String: String],
                             body: [String: Any]?) throws -> URLRequest {
        var comps = URLComponents(url: base.appendingPathComponent(path), resolvingAgainstBaseURL: false)!
        if !query.isEmpty {
            comps.queryItems = query.map { URLQueryItem(name: $0.key, value: $0.value) }
        }
        var req = URLRequest(url: comps.url!)
        req.httpMethod = method
        if let token { req.setValue("Bearer \(token)", forHTTPHeaderField: "Authorization") }
        if let body {
            req.setValue("application/json", forHTTPHeaderField: "Content-Type")
            req.httpBody = try JSONSerialization.data(withJSONObject: body)
        }
        return req
    }

    func raw(_ method: String, _ path: String, query: [String: String] = [:], body: [String: Any]? = nil,
             base explicit: URL? = nil) async throws -> Data {
        let base: URL
        if let explicit { base = explicit } else { base = try await baseURL() }
        let req = try makeRequest(base: base, method: method, path: path, query: query, body: body)
        let data: Data
        let resp: URLResponse
        do {
            (data, resp) = try await session.data(for: req)
        } catch {
            chosenBase = nil
            throw HubError(status: 0, message: "The hub did not answer. \(error.localizedDescription)")
        }
        let status = (resp as? HTTPURLResponse)?.statusCode ?? 0
        guard (200..<300).contains(status) else {
            var message = "The hub returned an error (\(status))."
            if let obj = try? JSONSerialization.jsonObject(with: data) as? [String: Any] {
                if let detail = obj["detail"] as? String { message = detail }
                else if let list = obj["detail"] as? [[String: Any]], let msg = list.first?["msg"] as? String { message = msg }
            }
            throw HubError(status: status, message: message)
        }
        return data
    }

    func call<T: Decodable>(_ method: String, _ path: String, query: [String: String] = [:],
                            body: [String: Any]? = nil, base: URL? = nil) async throws -> T {
        let data = try await raw(method, path, query: query, body: body, base: base)
        return try HubClient.decoder.decode(T.self, from: data)
    }

    // MARK: convenience

    func hubInfo(at base: URL) async throws -> HubInfo { try await call("GET", "hub", base: base) }

    func login(idToken: String, invite: String?, base: URL) async throws -> LoginResponse {
        var body: [String: Any] = ["id_token": idToken, "timezone": TimeZone.current.identifier]
        if let invite, !invite.isEmpty { body["invite_code"] = invite }
        return try await call("POST", "auth/login", body: body, base: base)
    }

    func rooms() async throws -> [Room] { try await call("GET", "rooms") }
    func nodes() async throws -> [MonitorNode] { try await call("GET", "nodes") }

    func timeline(room: Int, start: Date, end: Date, points: Int = 600) async throws -> Timeline {
        try await call("GET", "rooms/\(room)/timeline",
                       query: ["start": String(start.timeIntervalSince1970),
                               "end": String(end.timeIntervalSince1970), "points": String(points)])
    }

    func audio(room: Int, start: Double, end: Double) async throws -> Data {
        try await raw("GET", "rooms/\(room)/audio", query: ["start": String(start), "end": String(end)])
    }

    /// The hub's own copy of a tagged clip, kept after the rolling recording is gone.
    func labelAudio(_ id: Int) async throws -> Data {
        let base = try await baseURL()
        let req = try makeRequest(base: base, method: "GET", path: "labels/\(id)/audio", query: [:], body: nil)
        let (data, resp) = try await session.data(for: req)
        guard (resp as? HTTPURLResponse)?.statusCode == 200 else {
            throw HubError(status: (resp as? HTTPURLResponse)?.statusCode ?? 0, message: "That clip could not be played.")
        }
        return data
    }

    /// Every tagged clip as one zip, saved where the share sheet can reach it.
    func exportTags() async throws -> URL {
        let base = try await baseURL()
        var req = try makeRequest(base: base, method: "GET", path: "system/export-tags", query: [:], body: nil)
        req.timeoutInterval = 180
        let (temp, resp) = try await session.download(for: req)
        guard (resp as? HTTPURLResponse)?.statusCode == 200 else {
            throw HubError(status: (resp as? HTTPURLResponse)?.statusCode ?? 0, message: "The hub could not make the file. Is it updated?")
        }
        let out = FileManager.default.temporaryDirectory.appendingPathComponent("wren-tagged-clips.zip")
        try? FileManager.default.removeItem(at: out)
        try FileManager.default.moveItem(at: temp, to: out)
        return out
    }

    func liveURL(room: Int) async throws -> URL {
        let base = try await baseURL()
        var comps = URLComponents(url: base.appendingPathComponent("rooms/\(room)/live"), resolvingAgainstBaseURL: false)!
        comps.scheme = base.scheme == "https" ? "wss" : "ws"
        comps.queryItems = [URLQueryItem(name: "token", value: token ?? "")]
        return comps.url!
    }
}
