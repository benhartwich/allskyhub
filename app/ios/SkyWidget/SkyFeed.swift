import Foundation
import ImageIO
import UIKit
import WidgetKit

/// German on a phone set to German, English everywhere else (lib/l10n.dart).
let widgetEnglish: Bool = {
  for language in Locale.preferredLanguages {
    if language.hasPrefix("de") { return false }
    if language.hasPrefix("en") { return true }
  }
  return true
}()

func tr(_ de: String, _ en: String) -> String { widgetEnglish ? en : de }

/// What the hub says about the camera (server api/widget.py `WidgetState`).
struct CameraState: Codable {
  var name: String
  var online: Bool
  var image_at: String?
  var tonight: String?
  var cloud_cover: Double?

  var imageDate: Date? {
    // Seconds in UTC; the hub's fractions of a second do not matter here.
    image_at.flatMap { ISO8601DateFormatter().date(from: String($0.prefix(19)) + "Z") }
  }
}

struct SkyEntry: TimelineEntry {
  enum Status {
    case current
    case unreachable
    case chooseCamera
    case noAccess
  }

  var date: Date
  var status: Status
  var name: String
  var state: CameraState?
  var image: UIImage?

  static func sample(at date: Date) -> SkyEntry {
    SkyEntry(
      date: date, status: .current, name: "allskyhub",
      state: CameraState(
        name: "allskyhub", online: true, image_at: nil,
        tonight: tr(
          "Klar und dunkel von 22:00 bis 03:00 Uhr.", "Clear and dark from 22:00 to 03:00."),
        cloud_cover: 0.12),
      image: nil)
  }
}

struct SkyProvider: TimelineProvider {
  func placeholder(in context: Context) -> SkyEntry { .sample(at: Date()) }

  func getSnapshot(in context: Context, completion: @escaping (SkyEntry) -> Void) {
    Task {
      let entry = await SkyFeed.entry(at: Date())
      let chosen = entry.status == .current || !context.isPreview
      completion(chosen ? entry : .sample(at: Date()))
    }
  }

  func getTimeline(in context: Context, completion: @escaping (Timeline<SkyEntry>) -> Void) {
    Task {
      let now = Date()
      let entry = await SkyFeed.entry(at: now)
      // A wish: iOS itself decides when it runs the widget.
      let minutes: Double = entry.status == .unreachable ? 15 : 30
      completion(Timeline(entries: [entry], policy: .after(now.addingTimeInterval(minutes * 60))))
    }
  }
}

enum SkyFeed {
  private enum Failure: Error {
    case unauthorized
    case http
  }

  static func entry(at now: Date) async -> SkyEntry {
    let camera: WidgetCamera
    switch WidgetStore.load() {
    case .camera(let stored): camera = stored
    case .empty:
      LastSeen.clear()
      return SkyEntry(date: now, status: .chooseCamera, name: "allskyhub")
    case .unreadable:
      return SkyEntry(date: now, status: .unreachable, name: "allskyhub")
    }
    do {
      let data = try await get("/api/v1/widget", of: camera)
      let state = try JSONDecoder().decode(CameraState.self, from: data)
      let last = LastSeen.read(for: camera)
      // No picture yet, or this one failed: the last one stays, with its own time.
      let picture = try? await get("/api/v1/widget/image.jpg", of: camera)
      guard let picture = picture, let image = shrink(picture) else {
        var older = state
        older.image_at = last?.state.image_at
        return SkyEntry(
          date: now, status: .current, name: state.name, state: older,
          image: last.flatMap { shrink($0.picture) })
      }
      LastSeen.write(state, picture, for: camera)
      return SkyEntry(date: now, status: .current, name: state.name, state: state, image: image)
    } catch Failure.unauthorized {
      LastSeen.clear()
      return SkyEntry(date: now, status: .noAccess, name: camera.name)
    } catch {
      let last = LastSeen.read(for: camera)
      return SkyEntry(
        date: now, status: .unreachable, name: last?.state.name ?? camera.name,
        state: last?.state, image: last.flatMap { shrink($0.picture) })
    }
  }

  private static func get(_ path: String, of camera: WidgetCamera) async throws -> Data {
    guard let url = URL(string: camera.hub + path) else { throw Failure.http }
    var request = URLRequest(
      url: url, cachePolicy: .reloadIgnoringLocalCacheData, timeoutInterval: 8)
    request.setValue("Bearer \(camera.key)", forHTTPHeaderField: "Authorization")
    request.setValue(widgetEnglish ? "en" : "de", forHTTPHeaderField: "Accept-Language")
    let (data, response) = try await URLSession.shared.data(for: request)
    switch (response as? HTTPURLResponse)?.statusCode {
    case 200: return data
    case 401: throw Failure.unauthorized
    default: throw Failure.http
    }
  }

  /// iOS limits a widget's memory and the pixels it may show: decode small.
  private static func shrink(_ data: Data) -> UIImage? {
    let options: [CFString: Any] = [
      kCGImageSourceCreateThumbnailFromImageAlways: true,
      kCGImageSourceCreateThumbnailWithTransform: true,
      kCGImageSourceShouldCacheImmediately: true,
      kCGImageSourceThumbnailMaxPixelSize: 800,
    ]
    guard let source = CGImageSourceCreateWithData(data as CFData, nil),
      let image = CGImageSourceCreateThumbnailAtIndex(source, 0, options as CFDictionary)
    else { return nil }
    return UIImage(cgImage: image)
  }
}

/// The last picture and its values, in the widget's own folder, for when the hub is away.
struct LastSeen: Codable {
  var hub: String
  var key: String
  var state: CameraState
  var picture: Data

  private static var file: URL? {
    FileManager.default.urls(for: .cachesDirectory, in: .userDomainMask).first?
      .appendingPathComponent("last-seen.plist")
  }

  static func read(for camera: WidgetCamera) -> LastSeen? {
    guard let file = file, let data = try? Data(contentsOf: file),
      let last = try? PropertyListDecoder().decode(LastSeen.self, from: data),
      last.hub == camera.hub, last.key == camera.key
    else { return nil }
    return last
  }

  static func write(_ state: CameraState, _ picture: Data, for camera: WidgetCamera) {
    let last = LastSeen(hub: camera.hub, key: camera.key, state: state, picture: picture)
    guard let file = file, let data = try? PropertyListEncoder().encode(last) else { return }
    try? data.write(
      to: file, options: [.atomic, .completeFileProtectionUntilFirstUserAuthentication])
  }

  static func clear() {
    if let file = file { try? FileManager.default.removeItem(at: file) }
  }
}
