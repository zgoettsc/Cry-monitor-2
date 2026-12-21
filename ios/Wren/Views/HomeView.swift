import SwiftUI

struct HomeView: View {
    @Environment(AppState.self) private var state
    @State private var path: [Room] = []
    @State private var addingRoom = false
    @State private var newRoomName = ""

    var body: some View {
        TabView {
            NavigationStack(path: $path) {
                List {
                    if state.rooms.isEmpty {
                        ContentUnavailableView("No rooms yet", systemImage: "bed.double",
                                               description: Text("Add a room, then add a monitor to it from the Hub tab."))
                    }
                    ForEach(state.rooms) { room in
                        NavigationLink(value: room) { RoomRow(room: room) }
                    }
                }
                .navigationTitle("Rooms")
                .navigationDestination(for: Room.self) { RoomView(roomID: $0.id) }
                .toolbar {
                    if state.user?.isOwner == true {
                        Button { addingRoom = true } label: { Image(systemName: "plus") }
                    }
                }
                .refreshable { await state.refresh() }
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
            }
            .tabItem { Label("Rooms", systemImage: "bed.double.fill") }

            NavigationStack { HubView() }
                .tabItem { Label("Hub", systemImage: "house.fill") }
        }
        .onChange(of: state.openRoomID) { _, id in
            if let id, let room = state.rooms.first(where: { $0.id == id }) {
                path = [room]
                state.openRoomID = nil
            }
        }
    }
}

struct RoomRow: View {
    let room: Room

    var body: some View {
        HStack(spacing: 12) {
            Circle()
                .fill(room.online ? Color.green : Color.gray.opacity(0.5))
                .frame(width: 10, height: 10)
            VStack(alignment: .leading, spacing: 2) {
                Text(room.name).font(.headline)
                Text(subtitle).font(.footnote).foregroundStyle(.secondary)
            }
            Spacer()
            if room.unreviewed > 0 {
                Text("\(room.unreviewed)")
                    .font(.footnote.bold())
                    .padding(.horizontal, 8).padding(.vertical, 3)
                    .background(Color.accentColor.opacity(0.15), in: Capsule())
            }
        }
        .padding(.vertical, 4)
    }

    private var subtitle: String {
        if room.nodes.isEmpty { return "No monitor yet" }
        if !room.online { return "Monitor offline" }
        return room.shadowMode ? "Learning (alerts off)" : "Listening"
    }
}
