import SwiftUI

struct SignInView: View {
    @Environment(AppState.self) private var state
    @State private var busy = false

    var body: some View {
        VStack(spacing: 24) {
            Spacer()
            Image(systemName: "waveform.badge.mic")
                .font(.system(size: 64))
                .foregroundStyle(.tint)
            Text("Wren").font(.largeTitle.bold())
            Text("A cry monitor that learns your child's room and only alerts you when you're needed.")
                .multilineTextAlignment(.center)
                .foregroundStyle(.secondary)
                .padding(.horizontal, 32)
            Spacer()
            Button {
                busy = true
                Task { await state.signInWithGoogle(); busy = false }
            } label: {
                HStack {
                    if busy { ProgressView().tint(.white) }
                    Text("Sign in with Google").fontWeight(.semibold)
                }
                .frame(maxWidth: .infinity)
                .padding(.vertical, 6)
            }
            .buttonStyle(.borderedProminent)
            .disabled(busy)
            .padding(.horizontal, 32)
            .padding(.bottom, 40)
        }
    }
}

/// Finds the hub on the home network and pairs with it.
struct FindHubView: View {
    @Environment(AppState.self) private var state
    @State private var discovery = HubDiscovery()
    @State private var pairing: String?
    @State private var invite = ""
    @State private var showManual = false
    @State private var manualAddress = ""

    var body: some View {
        NavigationStack {
            List {
                Section {
                    if discovery.hubs.isEmpty {
                        HStack(spacing: 12) {
                            ProgressView()
                            Text("Looking for your hub on this WiFi…").foregroundStyle(.secondary)
                        }
                    }
                    ForEach(discovery.hubs) { hub in
                        Button {
                            pair(hub.url, id: hub.id)
                        } label: {
                            HStack {
                                Image(systemName: "house.fill").foregroundStyle(.tint)
                                VStack(alignment: .leading) {
                                    Text(hub.name).foregroundStyle(.primary)
                                    Text(hub.claimed ? "Already set up. Needs an invite code." : "New. Tap to set up.")
                                        .font(.footnote).foregroundStyle(.secondary)
                                }
                                Spacer()
                                if pairing == hub.id { ProgressView() }
                            }
                        }
                        .disabled(pairing != nil)
                    }
                } header: {
                    Text("Hubs nearby")
                } footer: {
                    if discovery.denied {
                        Text("Wren needs Local Network access. Turn it on in Settings › Privacy & Security › Local Network.")
                    } else {
                        Text("Plug in the hub (the Raspberry Pi), wait about two minutes, and keep your iPhone on the same WiFi.")
                    }
                }

                Section {
                    TextField("Invite code", text: $invite)
                        .textInputAutocapitalization(.characters)
                        .autocorrectionDisabled()
                } header: {
                    Text("Joining someone else's hub?")
                } footer: {
                    Text("The owner creates a code under Hub › People.")
                }

                Section {
                    Button("Enter the hub address instead") { showManual = true }
                    Button("Sign out", role: .destructive) { state.signOut() }
                }
            }
            .navigationTitle("Find your hub")
            .onAppear { discovery.start() }
            .onDisappear { discovery.stop() }
            .alert("Hub address", isPresented: $showManual) {
                TextField("https://… or http://192.168.1.50:8000", text: $manualAddress)
                    .textInputAutocapitalization(.never)
                    .autocorrectionDisabled()
                Button("Connect") {
                    var text = manualAddress.trimmingCharacters(in: .whitespaces)
                    if !text.contains("://") { text = "http://" + text }
                    if let url = URL(string: text) { pair(url, id: "manual") }
                }
                Button("Cancel", role: .cancel) {}
            }
        }
    }

    private func pair(_ url: URL, id: String) {
        pairing = id
        Task {
            _ = await state.pair(with: url, invite: invite)
            pairing = nil
        }
    }
}
