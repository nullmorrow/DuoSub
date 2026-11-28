package app.duosub.tablet

import com.sun.net.httpserver.HttpServer
import java.io.ByteArrayOutputStream
import java.net.InetSocketAddress
import java.net.SocketTimeoutException
import java.util.concurrent.ConcurrentLinkedQueue
import java.util.zip.GZIPOutputStream
import org.json.JSONObject
import org.junit.Assert.*
import org.junit.Test

class TabletTransportTest {
    private fun serverTest(action: (HttpServer, TabletClient) -> Unit) {
        val server = HttpServer.create(InetSocketAddress("127.0.0.1", 0), 0)
        server.start()
        try {
            TabletClient(PcAddress("http://127.0.0.1:${server.address.port}"), "example").use {
                action(server, it)
            }
        } finally { server.stop(0) }
    }

    @Test fun jsonDecodesGzipAndIdentityIncludingCompressedErrors() = serverTest { server, client ->
        val headers = ConcurrentLinkedQueue<String>()
        server.createContext("/v1/json") { exchange ->
            try {
                headers.add(exchange.requestHeaders.getFirst("Accept-Encoding"))
                val error = exchange.requestURI.query == "error"
                val text = if (error) """{"error":{"code":"disabled","message":"stopped"}}"""
                    else """{"text":"漢😀字"}"""
                val output = ByteArrayOutputStream()
                GZIPOutputStream(output).use { it.write(text.toByteArray(Charsets.UTF_8)) }
                val bytes = output.toByteArray()
                exchange.responseHeaders.set("Content-Encoding", "gzip")
                exchange.sendResponseHeaders(if (error) 503 else 200, bytes.size.toLong())
                exchange.responseBody.write(bytes)
            } finally { exchange.close() }
        }
        server.createContext("/v1/plain") { exchange ->
            try {
                val bytes = """{"ok":true}""".toByteArray(Charsets.UTF_8)
                exchange.sendResponseHeaders(200, bytes.size.toLong())
                exchange.responseBody.write(bytes)
            } finally { exchange.close() }
        }
        assertEquals("漢😀字", client.json("/v1/json").getString("text"))
        assertTrue(client.json("/v1/plain").getBoolean("ok"))
        val error = runCatching { client.json("/v1/json?error") }.exceptionOrNull()
        assertTrue(error is TabletHttpException)
        assertEquals("disabled", (error as TabletHttpException).code)
        assertEquals(listOf("gzip", "gzip"), headers.toList())
    }

    @Test fun videoAndFontRequestsKeepIdentityEncoding() = serverTest { server, client ->
        val headers = ConcurrentLinkedQueue<String>()
        for (path in listOf("/v1/episodes/ep/video", "/v1/fonts/hash")) server.createContext(path) { exchange ->
            try {
                headers.add(exchange.requestHeaders.getFirst("Accept-Encoding"))
                exchange.sendResponseHeaders(200, 1)
                exchange.responseBody.write(42)
            } finally { exchange.close() }
        }
        client.open("/v1/episodes/ep/video").use { it.input().use { input -> assertEquals(42, input.read()) } }
        client.open("/v1/fonts/hash").use { it.input().use { input -> assertEquals(42, input.read()) } }
        assertEquals(listOf("identity", "identity"), headers.toList())
    }

    @Test fun perRequestReadTimeoutIsApplied() = serverTest { server, client ->
        server.createContext("/v1/slow") { exchange ->
            try { Thread.sleep(250); exchange.sendResponseHeaders(200, -1) }
            finally { exchange.close() }
        }
        assertTrue(runCatching { client.json("/v1/slow", readTimeoutMs = 50) }.exceptionOrNull() is SocketTimeoutException)
        assertTrue(runCatching { client.open("/v1/slow", readTimeoutMs = 0) }.exceptionOrNull() is IllegalArgumentException)
    }

    @Test fun longPollCanOutlastDefaultReadTimeoutAndSendsWait() = serverTest { server, client ->
        val queries = ConcurrentLinkedQueue<String>()
        server.createContext("/v1/subtitle") { exchange ->
            try {
                queries.add(exchange.requestURI.rawQuery ?: "")
                if (exchange.requestURI.rawQuery?.contains("wait=25") == true) Thread.sleep(15500)
                val bytes = """{"revision":7,"unchanged":true}""".toByteArray(Charsets.UTF_8)
                exchange.sendResponseHeaders(200, bytes.size.toLong())
                exchange.responseBody.write(bytes)
            } finally { exchange.close() }
        }
        assertTrue(client.subtitle(7, 25).unchanged)
        assertTrue(client.subtitle(7).unchanged)
        assertTrue(client.subtitle(waitSeconds = 25).unchanged)
        assertEquals(listOf("since=7&wait=25", "since=7&wait=0", ""), queries.toList())
        assertTrue(runCatching { client.subtitle(7, 26) }.exceptionOrNull() is IllegalArgumentException)
        assertTrue(runCatching { client.subtitle(7, -1) }.exceptionOrNull() is IllegalArgumentException)
        assertTrue(runCatching { client.subtitle(-1) }.exceptionOrNull() is IllegalArgumentException)
    }
}
