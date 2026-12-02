import Foundation
import Security

private let selectors: [String: Any] = [
    kSecClass as String: kSecClassGenericPassword,
    kSecAttrService as String: "com.chuxuanfu.uscis-tracker.chatgpt",
    kSecAttrAccount as String: "primary-oauth",
    kSecAttrSynchronizable as String: false
]

private func result(_ data: [String: Any]) -> Never {
    guard let json = try? JSONSerialization.data(withJSONObject: data) else { exit(1) }
    FileHandle.standardOutput.write(json)
    exit(0)
}

private func decodeURL64(_ input: String) -> Data? {
    let text = input.replacingOccurrences(of: "-", with: "+").replacingOccurrences(of: "_", with: "/")
    return Data(base64Encoded: text + String(repeating: "=", count: (4 - text.count % 4) % 4))
}

private func der(_ tag: UInt8, _ bytes: Data) -> Data {
    let count = bytes.count
    if count < 128 { return Data([tag, UInt8(count)]) + bytes }
    var length: [UInt8] = []
    var remaining = count
    while remaining > 0 {
        length.insert(UInt8(remaining & 0xff), at: 0)
        remaining >>= 8
    }
    return Data([tag, 0x80 | UInt8(length.count)] + length) + bytes
}

private func derInteger(_ bytes: Data) -> Data {
    let value = Data(bytes.drop(while: { $0 == 0 }))
    return der(0x02, value.first.map { $0 >= 0x80 } == false ? value : Data([0]) + value)
}

private func verifyRS256(_ publicData: Data, _ message: Data, _ signature: Data) -> Bool {
    let attributes: [String: Any] = [
        kSecAttrKeyType as String: kSecAttrKeyTypeRSA,
        kSecAttrKeyClass as String: kSecAttrKeyClassPublic
    ]
    let algorithm: SecKeyAlgorithm = .rsaSignatureMessagePKCS1v15SHA256
    guard let key = SecKeyCreateWithData(publicData as CFData, attributes as CFDictionary, nil) else { return false }
    return SecKeyVerifySignature(key, algorithm, message as CFData, signature as CFData, nil)
}

private func verifyJWT(_ args: [String: Any]) -> Bool {
    guard let n = args["modulus"] as? String, let modulus = decodeURL64(n), (256...1024).contains(modulus.count),
          let e = args["exponent"] as? String, let exponent = decodeURL64(e), (1...8).contains(exponent.count),
          let signed = args["signed"] as? String, let s = args["signature"] as? String,
          let signature = decodeURL64(s) else { return false }
    let publicKey = der(0x30, derInteger(modulus) + derInteger(exponent))
    return verifyRS256(publicKey, Data(signed.utf8), signature)
}

func chatGPTSecurity(_ mode: String) -> Never {
    if mode == "self-test" {
        // This fixture contains only a public key and a signature over a synthetic message.
        var fixture: [String: Any] = [
            "modulus": "q5uqENh-3Rwgj1x9YMAvQ4wnp9YQLC1t3cep8_QU28zKescX503c5Yu-uyaTTnqJtMyNdRVw6xenoLwa8MX0igc4zcQxvaU2_uUCCrOFN7i6L3_madkSZjgcwI2LoksHDHn1lmW27UxtaK40-dnVh75dRdN8QdwoOqL7Ing5uFjznl4ULhzk9ye50zZL7zuTmI9bB7pfuPFp_ROjickl92z0cWmGGtgPeMISjy-EIy4JoqH6Xu6udNobV4Is9Ke-bBrx0ZiHihQg7Cn7I4qtsUOzU1pEa6ipM-qPWG7X7dcHrts6pE_Nx9XQoxvd8dPvBbsb5iDc4xDna_cbyar6wQ",
            "exponent": "AQAB",
            "signature": "UuCIvWVpXNdKgaQiJNG-4NgooqCTLjqQZgz-QGNHIHwoaHjdgY3lJYkUzLCCkBefBd6KE4fawEclGUwtCAAoB78XTkKsSR7_2QiIve3ipRhNfKbhTCuY4FHuaB2L9DVlUYcEAyTEGf223r2pfFiL2sfvQm3bB1TbsEExYysDXb63EZjiD_LcPujzkCfJVfu6_-snBB41ewERXeRsPFIRRZWP_6FINmQALwJeHHOgBboLYXC7boJioqEtpee9Kx-MZOc80LbibUpdX_nHVmU2-W2POmjFOGOG3F9xvTQVUH4Y8WWKZXBccfi-9i1O_qIXyXKb0-qsw4r556vE6piySQ",
            "signed": "USCIS Tracker signature fixture"
        ]
        guard verifyJWT(fixture) else { exit(1) }
        fixture["signed"] = "tampered"
        guard !verifyJWT(fixture) else { exit(1) }
        result(["valid": true])
    }
    let input = FileHandle.standardInput.readDataToEndOfFile()
    guard input.count <= 128 * 1024, let args = (try? JSONSerialization.jsonObject(with: input)) as? [String: Any] else { exit(1) }
    switch mode {
    case "load":
        var query = selectors
        query[kSecReturnData as String] = true
        query[kSecMatchLimit as String] = kSecMatchLimitOne
        var item: CFTypeRef?
        let status = SecItemCopyMatching(query as CFDictionary, &item)
        if status == errSecItemNotFound { result([:]) }
        guard status == errSecSuccess, let data = item as? Data,
              let stored = (try? JSONSerialization.jsonObject(with: data)) as? [String: Any] else { exit(1) }
        result(["credentials": stored])
    case "save":
        guard let record = args["credentials"] as? [String: Any], record["client_id"] is String,
              let data = try? JSONSerialization.data(withJSONObject: record) else { exit(1) }
        // Atomic update of the token set, including the rotating refresh token.
        let attribute = [kSecValueData as String: data]
        var status = SecItemUpdate(selectors as CFDictionary, attribute as CFDictionary)
        if status == errSecItemNotFound {
            var query = selectors
            query[kSecValueData as String] = data
            query[kSecAttrLabel as String] = "USCIS Tracker · ChatGPT OAuth"
            status = SecItemAdd(query as CFDictionary, nil)
        }
        guard status == errSecSuccess else { exit(1) }
        result(["saved": true])
    case "remove":
        let status = SecItemDelete(selectors as CFDictionary)
        guard status == errSecSuccess || status == errSecItemNotFound else { exit(1) }
        result(["removed": true])
    case "verify":
        result(["valid": verifyJWT(args)])
    default:
        exit(1)
    }
}
