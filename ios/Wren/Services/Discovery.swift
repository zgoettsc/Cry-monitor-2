import Foundation
import Network
import Observation

/// A hub seen on the home network.
struct FoundHub: Identifiable, Equatable {
    var id: String          // hub id from its TXT record
    var name: String
    var claimed: Bool
    /// The hub answers at wren-<id>.local, which iOS resolves by itself.
    var url: URL { URL(string: "http://wren-\(id).local:8000")! }
}

/// Finds hubs by Bonjour (service type _crymonitor._tcp).
@Observable
final class HubDiscovery {
    var hubs: [FoundHub] = []
    var denied = false
    private var browser: NWBrowser?

    func start() {
        stop()
        let params = NWParameters.tcp
        params.includePeerToPeer = false
        let b = NWBrowser(for: .bonjourWithTXTRecord(type: "_crymonitor._tcp", domain: nil), using: params)
        b.stateUpdateHandler = { [weak self] state in
            if case .waiting(let err) = state, case .dns(let code) = err, code == -65570 {
                DispatchQueue.main.async { self?.denied = true }
            }
        }
        b.browseResultsChangedHandler = { [weak self] results, _ in
            var found: [FoundHub] = []
            for r in results {
                guard case .service(let name, _, _, _) = r.endpoint else { continue }
                var id: String?
                var claimed = false
                if case .bonjour(let txt) = r.metadata {
                    id = txt["id"]
                    claimed = txt["claimed"] == "1"
                }
                // Fall back to the service name "Wren-<id>".
                let hubID = id ?? name.replacingOccurrences(of: "Wren-", with: "")
                found.append(FoundHub(id: hubID, name: name, claimed: claimed))
            }
            DispatchQueue.main.async { self?.hubs = found }
        }
        b.start(queue: .main)
        browser = b
    }

    func stop() {
        browser?.cancel()
        browser = nil
    }
}
