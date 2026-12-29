import SwiftUI

/// Two ways to make detection better with the clips already tagged: share them
/// as one file, or have an outside AI listen to them blind and compare its
/// answers with the tags. Nothing leaves the house until a button here is pressed.
struct ImproveView: View {
    @Environment(AppState.self) private var state

    @State private var exporting = false
    @State private var file: ExportFile?
    @State private var ear: SecondEarStatus?
    @State private var key = ""
    @State private var saving = false
    @State private var askStart = false

    private struct ExportFile: Identifiable {
        let url: URL
        var id: String { url.path }
    }

    var body: some View {
        Form {
            Group {
                exportSection
                if let ear {
                    if ear.hasKey { testSection(ear) } else { keySection }
                    if let d = ear.disagreements, !d.isEmpty { listenSection(d) }
                    if let r = ear.result { resultSection(r) }
                }
            }
            .listRowBackground(Theme.card)
        }
        .scrollContentBackground(.hidden)
        .background(Theme.bg.ignoresSafeArea())
        .navigationTitle("Improve detection")
        .navigationBarTitleDisplayMode(.inline)
        .task { await watch() }
        .sheet(item: $file) { f in ActivityView(items: [f.url]) }
        .confirmationDialog("Send \(ear?.waiting ?? 0) tagged clips to OpenAI?", isPresented: $askStart,
                            titleVisibility: .visible) {
            Button("Send them") { call("POST", "system/second-ear/start") }
            Button("Cancel", role: .cancel) {}
        } message: {
            Text("Up to about \(money(ear?.cost ?? 0)) on your OpenAI account. Some clips have your family's voices in them. No names or times are sent.")
        }
    }

    private var exportSection: some View {
        Section {
            Button {
                exporting = true
                Task {
                    await state.run { file = ExportFile(url: try await HubClient.shared.exportTags()) }
                    exporting = false
                }
            } label: {
                HStack {
                    Text(exporting ? "Making the file…" : "Export tagged clips")
                    if exporting { Spacer(); ProgressView() }
                }
            }
            .disabled(exporting)
        } header: {
            Text("Your tagged clips")
        } footer: {
            Text("One file with only the clips you have tagged, without names. You choose where it goes.")
        }
    }

    private var keySection: some View {
        Section {
            SecureField("OpenAI API key", text: $key)
                .textInputAutocapitalization(.never).autocorrectionDisabled()
            Button(saving ? "Saving…" : "Save key") {
                saving = true
                call("PUT", "system/second-ear/key", body: ["api_key": key]) { key = ""; saving = false }
            }
            .disabled(saving || key.trimmingCharacters(in: .whitespaces).count < 20)
        } header: {
            Text("Second opinion from an AI")
        } footer: {
            Text("The key is stored only on your hub. Saving it sends nothing.")
        }
    }

    private func testSection(_ ear: SecondEarStatus) -> some View {
        Section {
            if ear.running {
                HStack {
                    Text("Listening. \(ear.waiting) left…")
                    Spacer()
                    ProgressView()
                }
                Button("Stop", role: .destructive) { call("POST", "system/second-ear/stop") }
            } else {
                Button(ear.waiting == 0 ? "All tagged clips checked" : "Test it on \(ear.waiting) tagged clips") { askStart = true }
                    .disabled(ear.waiting == 0)
                Button("Remove the key", role: .destructive) { call("DELETE", "system/second-ear/key") }
            }
            if let message = ear.message, !ear.running {
                Text(message).foregroundStyle(Theme.yellow)
            }
        } header: {
            Text("Second opinion from an AI")
        } footer: {
            Text("\(ear.model) hears each clip without seeing your tag, so its answers can be marked against yours. It never changes your tags and takes no part in alerts.")
        }
    }

    private func listenSection(_ items: [Disagreement]) -> some View {
        Section {
            ForEach(items) { d in
                VStack(alignment: .leading, spacing: 8) {
                    Text("\(d.room) · \(Date(timeIntervalSince1970: d.startTs).formatted(date: .abbreviated, time: .shortened))")
                        .font(.system(size: 13)).foregroundStyle(.secondary)
                    Text("You: \(SoundClass.title(d.cls)). AI: \(SoundClass.title(d.earCls)).").fontWeight(.medium)
                    if !d.heard.isEmpty {
                        Text(d.heard).font(.system(size: 14)).foregroundStyle(.secondary)
                    }
                    HStack(spacing: 12) {
                        Button { Task { await state.run { try await AudioService.shared.playTag(d.id) } } } label: {
                            Label("Play", systemImage: "play.fill")
                        }
                        Button("Keep") { settle(d, d.cls) }
                        Menu("Change") {
                            ForEach(SoundClass.all.filter { $0 != d.cls }, id: \.self) { cls in
                                Button(SoundClass.title(cls)) { settle(d, cls) }
                            }
                        }
                    }
                    .buttonStyle(.bordered)
                }
                .padding(.vertical, 4)
            }
        } header: {
            Text("Worth a second listen")
        } footer: {
            Text("Only your answer counts. When the list is empty, Wren learns from anything you changed.")
        }
    }

    private func settle(_ d: Disagreement, _ cls: String) {
        call("POST", "system/second-ear/settle/\(d.id)", body: ["cls": cls])
    }

    private func resultSection(_ r: SecondEarMarks) -> some View {
        Section {
            LabeledContent("Same answer as you", value: "\(r.same) of \(r.clips)")
            LabeledContent("Cries, screams, calls caught", value: "\(r.alertCaught) of \(r.alertCaught + r.alertMissed)")
            LabeledContent("Other sounds it called one of those", value: "\(r.alertFalse)")
            ForEach(SoundClass.all.filter { r.kinds[$0] != nil }, id: \.self) { cls in
                if let k = r.kinds[cls] {
                    LabeledContent(SoundClass.title(cls), value: "\(k.same) of \(k.clips)")
                        .font(.system(size: 14)).foregroundStyle(.secondary)
                }
            }
        } header: {
            Text("How it compares with your tags")
        }
    }

    private func money(_ dollars: Double) -> String { String(format: "$%.2f", max(0.01, dollars)) }

    private func watch() async {
        await state.run { ear = try await HubClient.shared.call("GET", "system/second-ear") }
        while !Task.isCancelled {
            try? await Task.sleep(for: .seconds(4))
            if ear?.running == true, !Task.isCancelled {
                ear = (try? await HubClient.shared.call("GET", "system/second-ear")) ?? ear
            }
        }
    }

    private func call(_ method: String, _ path: String, body: [String: Any]? = nil, then: (() -> Void)? = nil) {
        Task {
            await state.run { ear = try await HubClient.shared.call(method, path, body: body) }
            then?()
        }
    }
}
