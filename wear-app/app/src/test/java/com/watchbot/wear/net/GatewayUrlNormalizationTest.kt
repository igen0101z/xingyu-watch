package com.watchbot.wear.net

import org.junit.Assert.assertEquals
import org.junit.Assert.assertFalse
import org.junit.Assert.assertNull
import org.junit.Assert.assertTrue
import org.junit.Test

/**
 * Shared URL normalization & pairing helper unit tests (C-17).
 * Must match Python `gateway/tests/test_c17_watch_pairing.py::test_c17_normalize_watch_ws_url_table`.
 */
class GatewayUrlNormalizationTest {

    @Test
    fun normalizeWsUrl_matchesSharedTruthTable() {
        val cases = listOf(
            "192.168.1.50" to "ws://192.168.1.50:18765/ws/watch",
            "192.168.1.50:9000" to "ws://192.168.1.50:9000/ws/watch",
            "10.0.0.12" to "ws://10.0.0.12:18765/ws/watch",
            "172.20.1.8:8080" to "ws://172.20.1.8:8080/ws/watch",
            "100.64.1.5" to "ws://100.64.1.5:18765/ws/watch",
            "nas.local" to "ws://nas.local:18765/ws/watch",
            "nas.local:9000" to "ws://nas.local:9000/ws/watch",
            "localhost" to "ws://localhost:18765/ws/watch",
            "watch.example.com" to "wss://watch.example.com/ws/watch",
            "10.evil.com" to "wss://10.evil.com/ws/watch",
            "192.168.1.1.example.com" to "wss://192.168.1.1.example.com/ws/watch",
            "https://watch.example.com" to "wss://watch.example.com/ws/watch",
            "http://192.168.1.50:9000" to "ws://192.168.1.50:9000/ws/watch",
            "ws://192.168.1.50:18765/ws/watch" to "ws://192.168.1.50:18765/ws/watch",
            "wss://watch.example.com/ws/watch" to "wss://watch.example.com/ws/watch",
            // Security (#16): non-LAN plaintext ws:// or http:// upgrades to wss://
            "http://watch.example.com" to "wss://watch.example.com/ws/watch",
            "ws://watch.example.com/ws/watch" to "wss://watch.example.com/ws/watch",
            "" to "",
        )
        for ((raw, expected) in cases) {
            assertEquals("Failed for '$raw'", expected, GatewayClient.normalizeWsUrl(raw))
        }
    }

    @Test
    fun pairingHttpBaseUrl_allowsHttpOnlyForLan() {
        assertEquals("http://192.168.1.50:18765", GatewayClient.pairingHttpBaseUrl("192.168.1.50"))
        assertEquals("http://192.168.1.50:9000", GatewayClient.pairingHttpBaseUrl("192.168.1.50:9000"))
        assertEquals("http://nas.local:18765", GatewayClient.pairingHttpBaseUrl("nas.local"))
        assertEquals("https://watch.example.com", GatewayClient.pairingHttpBaseUrl("watch.example.com"))
        assertEquals("https://watch.example.com", GatewayClient.pairingHttpBaseUrl("http://watch.example.com"))
        assertEquals("https://watch.example.com", GatewayClient.pairingHttpBaseUrl("https://watch.example.com/ws/watch"))
        assertNull(GatewayClient.pairingHttpBaseUrl(""))
        assertNull(GatewayClient.pairingHttpBaseUrl("ftp://bad.example"))
    }

    @Test
    fun isLanUrl_rejectsDeceptivePublicDomains() {
        assertTrue(GatewayClient.isLanUrl("ws://192.168.1.50:18765/ws/watch"))
        assertTrue(GatewayClient.isLanUrl("ws://nas.local:18765/ws/watch"))
        assertFalse(GatewayClient.isLanUrl("wss://10.evil.com/ws/watch"))
        assertFalse(GatewayClient.isLanUrl("wss://192.168.1.1.example.com/ws/watch"))
        assertFalse(GatewayClient.isLanUrl("wss://watch.example.com/ws/watch"))
    }

    @Test
    fun formatSpacedCode_addsCenterSpaceForSixDigits() {
        assertEquals("123 456", WatchPairingClient.formatSpacedCode("123456"))
        assertEquals("007 890", WatchPairingClient.formatSpacedCode("007890"))
    }

    /** C-60: the address of another Gateway stayed, was tried first and refused the new key. */
    @Test
    fun addressesAfterPairing_keepNothingOfAnotherGateway() {
        val home = "ws://192.168.1.50:18765/ws/watch"
        val outside = "wss://watch.example.com/ws/watch"
        val other = "wss://other.example.com/ws/watch"
        fun after(entered: String, remote: String = "") = GatewayClient.addressesAfterPairing(entered, remote, home, outside)
        assertEquals("" to other, after("https://other.example.com"))
        assertEquals("ws://10.0.0.12:18765/ws/watch" to "", after("10.0.0.12"))
        assertEquals("ws://10.0.0.12:18765/ws/watch" to other, after("10.0.0.12", "other.example.com"))
        assertEquals(home to outside, after("192.168.1.50")) // the same Gateway, paired again
        assertEquals(home to outside, after("watch.example.com"))
        assertEquals(home to other, after("192.168.1.50", "other.example.com"))
        assertEquals("" to other, GatewayClient.addressesAfterPairing("other.example.com", "", "", ""))
    }
}
