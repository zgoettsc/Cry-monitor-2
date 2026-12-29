import SwiftUI
import UniformTypeIdentifiers

/// Everything about the hub itself: monitors, people, alert delivery, away access.
struct HubView: View {
    @Environment(AppState.self) private var state
    @State private var system: SystemInfo?
    @State private var people: [User] = []
    @State private var inviteCode: String?
    @State private var addingMonitor = false
    @State private var confirmUnpair = false
    @State private var updating = false
    @State private var pushResult: String?
    @State private var addingRoom = false
    @State private var newRoomName = ""
    @Environment(\.dismiss) private var dismiss

    @State private var copiedDiagnostics = false
    @State private var updateResult: String?
    @State private var healthMinutes = 30
    private var isOwner: Bool { state.user?.isOwner == true }

    var body: some View {
        List {
            Group {
            Section {
                ForEach(state.rooms) { room in
                    LabeledContent(room.name, value: room.nodes.isEmpty ? "No monitor" : (room.online ? "Online" : "Offline"))
                }
                if isOwner {
                    Button { addingRoom = true } label: { Label("Add a room", systemImage: "plus.circle.fill") }
                }
            } header: {
                Text("Rooms")
            }

            Section {
                if state.nodes.isEmpty {
                    Text("No monitors yet").foregroundStyle(.secondary)
                }
                ForEach(state.nodes) { node in MonitorRow(node: node) }
                // Setting up a monitor runs over Bluetooth, so offer it even when the
                // hub can't be reached and we don't yet know who is signed in.
                if state.user?.isOwner ?? true {
                    Button { addingMonitor = true } label: { Label("Add a monitor", systemImage: "plus.circle.fill") }
                }
            } header: {
                Text("Monitors")
            } footer: {
                Text("A monitor shows up here by itself once it is on your WiFi. Pick which room it is in.")
            }

            Section("People") {
                ForEach(people) { person in
                    LabeledContent(person.name.isEmpty ? person.email : person.name, value: person.isOwner ? "Owner" : "Member")
                }
                if isOwner {
                    if let inviteCode {
                        LabeledContent("Invite code (7 days, one use)") {
                            Text(inviteCode).font(.body.monospaced()).textSelection(.enabled)
                        }
                    }
                    Button("Create an invite code") {
                        Task {
                            await state.run {
                                let inv: Invite = try await HubClient.shared.call("POST", "invites")
                                inviteCode = inv.code
                            }
                        }
                    }
                }
            }

            Section {
                if let system {
                    LabeledContent("Alert delivery", value: system.pushConfigured ? "Ready" : "Needs an Apple key")
                }
                if isOwner {
                    NavigationLink("Set up alert delivery") { PushSetupView { await load() } }
                }
                Button("Send me a test alert") {
                    Task {
                        state.requestNotifications()
                        await state.run {
                            let r: TestPushResponse = try await HubClient.shared.call("POST", "system/test-push")
                            pushResult = r.sent > 0 ? "Sent. It should arrive in a few seconds."
                                                    : "Nothing was sent. Check that notifications are allowed and alert delivery is set up."
                        }
                    }
                }
                if let pushResult { Text(pushResult).font(.footnote).foregroundStyle(.secondary) }
            } header: {
                Text("Alerts")
            }

            Section {
                if let system {
                    LabeledContent("Away from home", value: system.remoteUrl == nil ? "Off" : "On")
                }
                if isOwner {
                    NavigationLink("Set up away-from-home access") { RemoteSetupView { await load(); await state.refresh() } }
                }
            } header: {
                Text("Remote access")
            } footer: {
                Text("Alerts reach you anywhere either way. This is only needed to listen live or review sounds while you are out.")
            }

            if system != nil {
                Section {
                    Picker("Tell me after", selection: $healthMinutes) {
                        Text("5 minutes").tag(5)
                        Text("15 minutes").tag(15)
                        Text("30 minutes").tag(30)
                        Text("60 minutes").tag(60)
                        Text("Never").tag(0)
                    }
                    .onChange(of: healthMinutes) { _, minutes in
                        Task {
                            await state.run {
                                let _: MySettings = try await HubClient.shared.call(
                                    "PUT", "me/settings", body: ["health_alert_minutes": minutes])
                            }
                        }
                    }
                } header: {
                    Text("Monitor problems")
                } footer: {
                    Text("A notification when a monitor has been offline, or its microphone silent, for this long. The room is not being listened to during that time. The app shows the problem straight away either way.")
                }
            }

            if system == nil && !state.hubReachable {
                Section {
                    Button("Try again") { Task { await state.refresh(); await load() } }
                } header: {
                    Text("System")
                } footer: {
                    Text("Can't reach your hub right now. Hub details and the software update appear here once it answers.")
                }
            }

            if let system {
                Section("System") {
                    LabeledContent("Hub", value: "\(system.name) · v\(system.version)")
                    LabeledContent("Sound model", value: system.modelReady ? "Ready" : "Not installed")
                    LabeledContent("Storage free", value: "\(Int(system.diskFreeGb)) of \(Int(system.diskTotalGb)) GB")
                    LabeledContent("Audio kept for review",
                                   value: system.audioRetentionHours >= 48
                                       ? "Until storage is 80% full" : "\(system.audioRetentionHours) hours")
                    LabeledContent("Monitor software", value: system.firmwareVersion ?? "None on hub yet")
                    if isOwner {
                        Button {
                            updating = true
                            updateResult = nil
                            Task {
                                let before = system
                                await state.run { let _: OKResponse = try await HubClient.shared.call("POST", "system/update") }
                                updateResult = await waitForUpdate(from: before)
                                updating = false
                            }
                        } label: {
                            HStack {
                                Text(updating ? "Updating (about 2 minutes)…" : (updateResult ?? "Update hub software"))
                                if updating {
                                    Spacer()
                                    ProgressView()
                                }
                            }
                        }
                        .disabled(updating)

                        Button {
                            Task {
                                await state.run {
                                    let r: DiagnosticsResponse = try await HubClient.shared.call("GET", "system/diagnostics")
                                    UIPasteboard.general.string = r.text
                                    copiedDiagnostics = true
                                }
                            }
                        } label: {
                            Text(copiedDiagnostics ? "Copied. Paste it into your chat." : "Copy diagnostics")
                        }
                    }
                }
            }

            if isOwner && system != nil {
                Section {
                    NavigationLink("Improve detection") { ImproveView() }
                } footer: {
                    Text("Share your tagged clips to work on the detector, or test an outside AI on them.")
                }
            }

            Section {
                LabeledContent("Signed in as", value: state.googleEmail ?? "")
                Button("Disconnect from this hub", role: .destructive) { confirmUnpair = true }
                Button("Sign out", role: .destructive) { state.signOut() }
            }
            }
            .listRowBackground(Theme.card)
        }
        .scrollContentBackground(.hidden)
        .background(Theme.bg.ignoresSafeArea())
        .toolbar { ToolbarItem(placement: .confirmationAction) { Button("Done") { dismiss() } } }
        .alert("New room", isPresented: $addingRoom) {
            TextField("Name (for example, Nursery)", text: $newRoomName)
            Button("Add") {
                let name = newRoomName.trimmingCharacters(in: .whitespaces)
                newRoomName = ""
                guard !name.isEmpty else { return }
                Task {
                    await state.run {
                        let _: Room = try await HubClient.shared.call("POST", "rooms", body: ["name": name])
                    }
                    await state.refresh()
                }
            }
            Button("Cancel", role: .cancel) { newRoomName = "" }
        }
        .navigationTitle("Hub")
        .task { await load() }
        .refreshable { await state.refresh(); await load() }
        .sheet(isPresented: $addingMonitor, onDismiss: { Task { await state.refresh() } }) {
            ProvisionView()
        }
        .confirmationDialog("Disconnect this phone from the hub?", isPresented: $confirmUnpair, titleVisibility: .visible) {
            Button("Disconnect", role: .destructive) { state.unpair() }
        }
    }

    private func load() async {
        await state.run {
            system = try await HubClient.shared.call("GET", "system")
            people = try await HubClient.shared.call("GET", "users")
        }
        if let mine: MySettings = try? await HubClient.shared.call("GET", "me/settings") {
            healthMinutes = mine.healthAlertMinutes
        }
    }

    /// The hub restarts at the end of an update. Watch for the restarted hub
    /// (or a new version) and say plainly what happened.
    private func waitForUpdate(from before: SystemInfo?) async -> String {
        for _ in 0..<60 {                                     // up to 5 minutes
            try? await Task.sleep(for: .seconds(5))
            guard let now: SystemInfo = try? await HubClient.shared.call("GET", "system") else { continue }
            let restarted = now.startedAt != nil && now.startedAt != before?.startedAt
            if now.version != before?.version || restarted {
                system = now
                await state.refresh()
                return now.version == before?.version
                    ? "Already up to date (v\(now.version))" : "Updated to v\(now.version)"
            }
        }
        await load()
        return "Update did not finish. Tap to try again."
    }
}

struct MonitorRow: View {
    let node: MonitorNode
    @Environment(AppState.self) private var state

    private var roomName: String {
        state.rooms.first { $0.id == node.roomId }?.name ?? "Not in a room"
    }

    var body: some View {
        HStack {
            Circle().fill(node.online ? Color.green : Color.gray.opacity(0.5)).frame(width: 10, height: 10)
            VStack(alignment: .leading, spacing: 2) {
                Text(node.id).font(.body.monospaced())
                Text("\(node.online ? "Online" : "Offline") · signal \(node.rssi) dBm · v\(node.fwVersion.isEmpty ? "?" : node.fwVersion)")
                    .font(.caption).foregroundStyle(.secondary)
                if let mics = node.micText {
                    Label(mics, systemImage: node.micDown ? "exclamationmark.triangle.fill" : "mic.fill")
                        .font(.caption).foregroundStyle(node.micDown ? AnyShapeStyle(Theme.yellow) : AnyShapeStyle(.secondary))
                }
            }
            Spacer()
            if state.user?.isOwner == true {
                Menu {
                    ForEach(state.rooms) { room in
                        Button(room.name) { assign(room.id) }
                    }
                    Button("Not in a room") { assign(nil) }
                    Button("Forget this monitor", role: .destructive) { forget() }
                } label: {
                    Text(roomName).font(.footnote)
                }
            } else {
                Text(roomName).font(.footnote).foregroundStyle(.secondary)
            }
        }
    }

    private func assign(_ roomID: Int?) {
        Task {
            await state.run {
                let body: [String: Any] = ["room_id": roomID.map { $0 as Any } ?? NSNull()]
                let _: MonitorNode = try await HubClient.shared.call("PATCH", "nodes/\(node.id)", body: body)
            }
            await state.refresh()
        }
    }

    private func forget() {
        Task {
            await state.run { let _: OKResponse = try await HubClient.shared.call("DELETE", "nodes/\(node.id)") }
            await state.refresh()
        }
    }
}

/// One-time: give the hub an Apple push key so it can send alerts to iPhones.
struct PushSetupView: View {
    var onDone: () async -> Void
    @Environment(AppState.self) private var state
    @Environment(\.dismiss) private var dismiss
    @State private var keyID = ""
    @State private var teamID = "T6TA85HP9X"
    @State private var keyText = ""
    @State private var picking = false
    @State private var saving = false

    var body: some View {
        Form {
            Section {
                Text("1. On a computer, open developer.apple.com › Account › Certificates, IDs & Profiles › Keys.")
                Text("2. Add a key, tick Apple Push Notifications service (APNs), and download the .p8 file.")
                Text("3. Save the file to iCloud Drive, then choose it below and type the Key ID shown next to it.")
            } header: {
                Text("One-time setup")
            }
            Section {
                Button(keyText.isEmpty ? "Choose the .p8 file" : "Key file loaded ✓") { picking = true }
                TextField("Key ID (10 characters)", text: $keyID)
                    .textInputAutocapitalization(.characters).autocorrectionDisabled()
                TextField("Team ID", text: $teamID)
                    .textInputAutocapitalization(.characters).autocorrectionDisabled()
            } footer: {
                Text("The key is stored only on your hub.")
            }
            Section {
                Button {
                    saving = true
                    Task {
                        await state.run {
                            let _: OKResponse = try await HubClient.shared.call(
                                "PUT", "system/apns", body: ["key_p8": keyText, "key_id": keyID, "team_id": teamID])
                            await onDone()
                            dismiss()
                        }
                        saving = false
                    }
                } label: { Text(saving ? "Saving…" : "Save") }
                .disabled(saving || keyText.isEmpty || keyID.count < 8 || teamID.isEmpty)
            }
        }
        .navigationTitle("Alert delivery")
        .navigationBarTitleDisplayMode(.inline)
        .fileImporter(isPresented: $picking, allowedContentTypes: [.data, .text, .item]) { result in
            guard case .success(let url) = result else { return }
            let scoped = url.startAccessingSecurityScopedResource()
            defer { if scoped { url.stopAccessingSecurityScopedResource() } }
            if let text = try? String(contentsOf: url, encoding: .utf8), text.contains("PRIVATE KEY") {
                keyText = text
            } else {
                state.errorMessage = "That file doesn't look like an Apple .p8 key."
            }
        }
    }
}

/// One-time: turn on access from outside the house through a Cloudflare tunnel.
struct RemoteSetupView: View {
    var onDone: () async -> Void
    @Environment(AppState.self) private var state
    @Environment(\.dismiss) private var dismiss
    @State private var token = ""
    @State private var address = "https://"
    @State private var saving = false

    var body: some View {
        Form {
            Section {
                Text("1. On a computer, open one.dash.cloudflare.com › Networks › Tunnels and create a tunnel (type: Cloudflared).")
                Text("2. Add a public hostname for it that points to http://localhost:8000.")
                Text("3. Copy the tunnel token (the long text after \"--token\") and paste it below, with the hostname you chose.")
            } header: {
                Text("One-time setup")
            }
            Section {
                TextField("Tunnel token", text: $token, axis: .vertical)
                    .lineLimit(3...6)
                    .textInputAutocapitalization(.never).autocorrectionDisabled()
                TextField("Public address", text: $address)
                    .textInputAutocapitalization(.never).autocorrectionDisabled().keyboardType(.URL)
            }
            Section {
                Button {
                    saving = true
                    Task {
                        await state.run {
                            let _: HubInfo = try await HubClient.shared.call(
                                "PUT", "system/remote",
                                body: ["tunnel_token": token.trimmingCharacters(in: .whitespacesAndNewlines),
                                       "public_url": address.trimmingCharacters(in: .whitespaces)])
                            await onDone()
                            dismiss()
                        }
                        saving = false
                    }
                } label: { Text(saving ? "Starting (up to a minute)…" : "Turn on") }
                .disabled(saving || token.count < 20 || !address.hasPrefix("https://"))
            }
        }
        .navigationTitle("Away-from-home access")
        .navigationBarTitleDisplayMode(.inline)
    }
}
