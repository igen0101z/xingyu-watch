package com.watchbot.wear.net

import com.watchbot.wear.avatar.RigSyncManager
import org.junit.Assert.assertEquals
import org.junit.Assert.assertNotNull
import org.junit.Assert.assertNull
import org.junit.Test
import java.net.InetAddress
import java.net.ServerSocket
import java.util.concurrent.CopyOnWriteArrayList
import kotlin.concurrent.thread

/** The key of a new pairing never goes to the address from before (C-63). */
class DownloadAccessTest {
    private val old = "ws://192.168.1.20:18765/ws/watch"
    private val new = "ws://192.168.1.30:18765/ws/watch"

    private fun picture(ws: String) = RigSyncManager.wsUrlToHttpBase(ws) + "/api/rigs/qianwen/face.webp?v=3"

    private fun DownloadAccess.keyFor(url: String) = request(url)?.let { it.header("Authorization") to it.header("X-WatchBot-Token") }

    @Test
    fun aPictureThatWasStillWaitingIsNotAskedForAfterPairingAgain() {
        val access = DownloadAccess().apply { set(listOf(old, "wss://old.example.com/ws/watch"), "old key") }
        assertEquals("Bearer old key" to "old key", access.keyFor(picture(old)))
        assertEquals("Bearer old key" to "old key", access.keyFor(picture("wss://old.example.com/ws/watch")))
        access.set(listOf(new, ""), " new key ")
        assertNull(access.request(picture(old)))
        assertNull(access.request(picture("wss://old.example.com/ws/watch")))
        assertEquals("Bearer new key" to "new key", access.keyFor(picture(new)))
    }

    @Test
    fun anAddressThatOnlyBeginsLikeItIsAnotherOne() {
        val access = DownloadAccess().apply { set(listOf("ws://192.168.1.2:1876/ws/watch", "wss://bot.example.com"), "key") }
        for (other in listOf("http://192.168.1.2:18765/api/rigs/a", "http://192.168.1.20:1876/api", "https://bot.example.com.evil.example/api", "http://bot.example.com/api")) {
            assertNull(other, access.request(other))
        }
        assertNotNull(access.request("http://192.168.1.2:1876/api/rigs/a"))
        assertNotNull(access.request("https://BOT.example.com/api/rigs/a"))
    }

    /** Answers every request with [answer], and writes down what was asked. */
    private fun server(asked: MutableList<String>, answer: String): ServerSocket {
        val socket = ServerSocket(0, 5, InetAddress.getByName("127.0.0.1"))
        thread(isDaemon = true) {
            while (!socket.isClosed) {
                val client = runCatching { socket.accept() }.getOrNull() ?: break
                client.use {
                    val lines = it.getInputStream().bufferedReader().run { generateSequence { readLine() }.takeWhile(String::isNotEmpty).toList() }
                    asked.add(lines.joinToString("\n"))
                    it.getOutputStream().write("$answer\r\nContent-Length: 0\r\nConnection: close\r\n\r\n".toByteArray())
                }
            }
        }
        return socket
    }

    @Test
    fun anAnswerThatPointsSomewhereElseIsNotFollowed() {
        val here = CopyOnWriteArrayList<String>()
        val elsewhere = CopyOnWriteArrayList<String>()
        server(elsewhere, "HTTP/1.1 200 OK").use { other ->
            server(here, "HTTP/1.1 302 Found\r\nLocation: http://127.0.0.1:${other.localPort}/api/rigs/a").use { gateway ->
                val access = DownloadAccess().apply { set(listOf("ws://127.0.0.1:${gateway.localPort}/ws/watch"), "my key") }
                val request = access.request("http://127.0.0.1:${gateway.localPort}/api/rigs/a")!!
                DownloadAccess.client(2, 2).newCall(request).execute().use { assertEquals(302, it.code) }
            }
        }
        assertEquals(1, here.count { "my key" in it })
        assertEquals(emptyList<String>(), elsewhere.toList())
    }

    @Test
    fun withoutAKeyOrAnAddress() {
        val access = DownloadAccess()
        assertNull(access.request(picture(old)))
        access.set(listOf("192.168.1.20", ""), "")  // as typed by hand
        assertEquals(null to null, access.keyFor(picture(old)))
        access.set(listOf("ws://bot.example.com/ws/watch"), "key")
        assertNull("not encrypted, and not at home", access.request("http://bot.example.com/api/rigs/a"))
    }
}
