import Foundation
import Security

/// Which camera the widget shows: the hub's address and a read-only widget key (server
/// api/widget.py, never the app's own token). Compiled into the app, which writes it, and
/// into the widget, which reads it. It lies in the keychain, in a group of its own: the
/// widget cannot see the app's group, where the login is.
struct WidgetCamera: Codable, Equatable {
  var hub: String
  var key: String
  var name: String
}

enum WidgetStore {
  enum Loaded {
    case camera(WidgetCamera)
    case empty
    /// Before the phone's first unlock, or another keychain error: not "no camera".
    case unreadable
  }

  private static let service = "org.allskyhub.app.widget"
  private static let account = "camera"
  private static let group = "org.allskyhub.app.widget-shared"

  /// App only: replaces the widget's camera.
  static func save(_ camera: WidgetCamera) -> Bool {
    guard let prefix = teamPrefix(), let data = try? JSONEncoder().encode(camera) else {
      return false
    }
    var item: [String: Any] = [
      kSecClass as String: kSecClassGenericPassword,
      kSecAttrService as String: service,
      kSecAttrAccount as String: account,
      kSecAttrAccessGroup as String: "\(prefix).\(group)",
    ]
    SecItemDelete(item as CFDictionary)
    item[kSecValueData as String] = data
    // The widget also updates while the phone is locked. Not carried to another phone.
    item[kSecAttrAccessible as String] = kSecAttrAccessibleAfterFirstUnlockThisDeviceOnly
    return SecItemAdd(item as CFDictionary, nil) == errSecSuccess
  }

  /// Without a group the keychain looks in all groups the caller may read.
  static func load() -> Loaded {
    let query: [String: Any] = [
      kSecClass as String: kSecClassGenericPassword,
      kSecAttrService as String: service,
      kSecAttrAccount as String: account,
      kSecReturnData as String: true,
      kSecMatchLimit as String: kSecMatchLimitOne,
    ]
    var found: CFTypeRef?
    let status = SecItemCopyMatching(query as CFDictionary, &found)
    if status == errSecItemNotFound { return .empty }
    guard status == errSecSuccess, let data = found as? Data,
      let camera = try? JSONDecoder().decode(WidgetCamera.self, from: data)
    else { return .unreadable }
    return .camera(camera)
  }

  /// The team id in front of every keychain group; iOS tells it only on an item.
  private static func teamPrefix() -> String? {
    var item: [String: Any] = [
      kSecClass as String: kSecClassGenericPassword,
      kSecAttrService as String: "org.allskyhub.app.team",
      kSecAttrAccount as String: "team",
      kSecReturnAttributes as String: true,
    ]
    var found: CFTypeRef?
    var status = SecItemCopyMatching(item as CFDictionary, &found)
    if status == errSecItemNotFound {
      item[kSecAttrAccessible as String] = kSecAttrAccessibleAfterFirstUnlockThisDeviceOnly
      status = SecItemAdd(item as CFDictionary, &found)
    }
    guard status == errSecSuccess, let attributes = found as? [String: Any],
      let full = attributes[kSecAttrAccessGroup as String] as? String
    else { return nil }
    return full.split(separator: ".").first.map(String.init)
  }
}
