import ESPProvision
import SwiftUI

/// Adds a new room monitor: find it over Bluetooth, send it the WiFi details,
/// then wait for it to appear on the hub and put it in a room.
struct ProvisionView: View {
    @Environment(AppState.self) private var state
    @Environment(\.dismiss) private var dismiss
    @State private var model = ProvisionModel()

    var body: some View {
        NavigationStack {
            Form {
                switch model.step {
                case .scanning:
                    Section {
                        HStack(spacing: 12) {
                            ProgressView()
                            Text("Looking for a new monitor…")
                        }
                    } footer: {
                        Text("Plug the monitor into the wall and stand near it. A new monitor has no WiFi yet. To move one to a different WiFi, hold its BOOT button for 5 seconds first.")
                    }
                case .pick(let devices):
                    Section("Monitors found") {
                        ForEach(devices, id: \.name) { device in
                            Button(device.name) { model.connect(device) }
                        }
                    }
                case .connecting:
                    Section {
                        HStack(spacing: 12) {
                            ProgressView()
                            Text("Connecting…")
                        }
                    }
                case .wifi(let networks):
                    if networks.isEmpty {
                        Section {
                            TextField("WiFi name", text: $model.ssid)
                                .textInputAutocapitalization(.never)
                                .autocorrectionDisabled()
                            Button("Look for networks again") { model.rescanNetworks() }
                        } header: {
                            Text("Type your WiFi name (2.4 GHz)")
                        } footer: {
                            Text("The monitor didn't list any networks, which can happen on the first try. Type the name exactly as it appears on your phone, or look again.")
                        }
                    } else {
                        Section("Choose your WiFi (2.4 GHz)") {
                            Picker("Network", selection: $model.ssid) {
                                ForEach(networks, id: \.self) { Text($0).tag($0) }
                            }
                            .pickerStyle(.inline)
                            .labelsHidden()
                        }
                        Section("Or type a network name") {
                            TextField("WiFi name", text: $model.ssid)
                                .textInputAutocapitalization(.never)
                                .autocorrectionDisabled()
                        }
                    }
                    Section {
                        SecureField("WiFi password", text: $model.password)
                        Button("Connect the monitor") { model.provision() }
                            .disabled(model.ssid.isEmpty)
                    } footer: {
                        Text("The password goes straight to the monitor over an encrypted Bluetooth link. It is not stored in the app or sent anywhere else.")
                    }
                case .sending:
                    Section {
                        HStack(spacing: 12) {
                            ProgressView()
                            Text("Sending WiFi details and joining…")
                        }
                    }
                case .waitingForHub(let nodeID):
                    Section {
                        HStack(spacing: 12) {
                            ProgressView()
                            Text("On WiFi. Waiting for it to find the hub…")
                        }
                    } footer: {
                        Text("Monitor \(nodeID). This usually takes under a minute.")
                    }
                case .assign(let nodeID):
                    Section("Which room is \(nodeID) in?") {
                        ForEach(state.rooms) { room in
                            Button(room.name) { assign(nodeID, room.id) }
                        }
                        if state.rooms.isEmpty {
                            Text("Add a room on the Rooms tab, then pick it for this monitor under Hub › Monitors.")
                                .foregroundStyle(.secondary)
                        }
                    }
                case .failed(let message):
                    Section {
                        Text(message)
                        Button("Try again") { model.scan() }
                    }
                }
            }
            .navigationTitle("Add a monitor")
            .navigationBarTitleDisplayMode(.inline)
            .toolbar { ToolbarItem(placement: .cancellationAction) { Button("Close") { dismiss() } } }
            .onAppear { model.scan() }
            .onDisappear { model.cancel() }
            .task(id: model.waitingNodeID) { await waitForNode() }
        }
    }

    /// After the monitor joins WiFi it announces itself to the hub; poll until it shows up.
    private func waitForNode() async {
        guard let nodeID = model.waitingNodeID else { return }
        for _ in 0..<45 {
            if Task.isCancelled { return }
            if let nodes = try? await HubClient.shared.nodes(), nodes.contains(where: { $0.id == nodeID && $0.online }) {
                await state.refresh()
                model.step = .assign(nodeID)
                return
            }
            try? await Task.sleep(for: .seconds(2))
        }
        model.step = .failed("The monitor joined WiFi but the hub hasn't heard from it. Check that the hub is on and on the same network, then look under Hub › Monitors in a minute.")
    }

    private func assign(_ nodeID: String, _ roomID: Int) {
        Task {
            await state.run {
                let _: MonitorNode = try await HubClient.shared.call("PATCH", "nodes/\(nodeID)", body: ["room_id": roomID])
            }
            await state.refresh()
            dismiss()
        }
    }
}

@Observable
final class ProvisionModel: ESPDeviceConnectionDelegate {
    enum Step {
        case scanning
        case pick([ESPDevice])
        case connecting
        case wifi([String])
        case sending
        case waitingForHub(String)
        case assign(String)
        case failed(String)
    }

    var step: Step = .scanning
    var ssid = ""
    var password = ""
    var waitingNodeID: String?
    private var device: ESPDevice?
    private var cancelled = false

    func scan() {
        cancelled = false
        waitingNodeID = nil
        step = .scanning
        // Drop any earlier link first: a monitor that is still connected stops
        // advertising, so a second search would not find it.
        device?.disconnect()
        device = nil
        ESPProvisionManager.shared.searchESPDevices(devicePrefix: "WREN_", transport: .ble, security: .secure) { devices, error in
            DispatchQueue.main.async {
                guard !self.cancelled else { return }
                if let devices, !devices.isEmpty {
                    if devices.count == 1 { self.connect(devices[0]) } else { self.step = .pick(devices) }
                } else {
                    self.step = .failed("No new monitor found nearby. Make sure it is plugged in and Bluetooth is on. " + (error?.description ?? ""))
                }
            }
        }
    }

    func cancel() {
        cancelled = true
        ESPProvisionManager.shared.stopESPDevicesSearch()
        device?.disconnect()
    }

    func connect(_ device: ESPDevice) {
        self.device = device
        step = .connecting
        device.connect(delegate: self) { status in
            DispatchQueue.main.async {
                switch status {
                case .connected:
                    self.loadNetworks()
                case .failedToConnect(let error):
                    self.step = .failed("Couldn't connect to the monitor. \(error.description)")
                default:
                    if case .connecting = self.step { self.step = .failed("The monitor disconnected. Try again.") }
                }
            }
        }
    }

    /// Ask the monitor which networks it can see. Its first scan often comes back
    /// empty, so try a few times, then fall back to typing the name.
    private func loadNetworks(attempt: Int = 1) {
        device?.scanWifiList { networks, _ in
            DispatchQueue.main.async {
                guard !self.cancelled else { return }
                var seen = Set<String>()
                let names = (networks ?? []).sorted { $0.rssi > $1.rssi }.map(\.ssid)
                    .filter { !$0.isEmpty && seen.insert($0).inserted }
                if names.isEmpty, attempt < 3 {
                    DispatchQueue.main.asyncAfter(deadline: .now() + 2) {
                        guard !self.cancelled else { return }
                        self.loadNetworks(attempt: attempt + 1)
                    }
                    return
                }
                if !names.isEmpty, self.ssid.isEmpty { self.ssid = names[0] }
                self.step = .wifi(names)
            }
        }
    }

    func rescanNetworks() {
        step = .connecting
        loadNetworks()
    }

    func provision() {
        guard let device else { return }
        step = .sending
        let nodeID = "wren-" + device.name.replacingOccurrences(of: "WREN_", with: "").lowercased()
        device.provision(ssid: ssid, passPhrase: password) { status in
            DispatchQueue.main.async {
                switch status {
                case .success:
                    self.password = ""
                    self.waitingNodeID = nodeID
                    self.step = .waitingForHub(nodeID)
                case .configApplied:
                    break
                case .failure(let error):
                    self.step = .failed("The monitor couldn't join that WiFi. Check the password and that it is a 2.4 GHz network. \(error.description)")
                }
            }
        }
    }

    // MARK: ESPDeviceConnectionDelegate

    func getProofOfPossesion(forDevice: ESPDevice, completionHandler: @escaping (String) -> Void) {
        completionHandler("wren-setup")   // matches PROV_POP in the firmware
    }

    func getUsername(forDevice: ESPDevice, completionHandler: @escaping (String?) -> Void) {
        completionHandler(nil)
    }
}
