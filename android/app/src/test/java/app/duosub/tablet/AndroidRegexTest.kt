package app.duosub.tablet

import java.io.File
import org.junit.Assert.*
import org.junit.Test

/**
 * Android compiles patterns with ICU, which rejects a literal brace that the desktop JVM lets through. Unit tests
 * run on the desktop JVM, so a pattern that passes here could still stop the app on the tablet (0.34.2 did:
 * `\{[^}]*}` threw PatternSyntaxException while the watch screen opened). These tests read the source instead.
 */
class AndroidRegexTest {
    /** Index of the first brace that is neither escaped, inside a character class, nor a counted quantifier. */
    private fun bareBrace(pattern: String): Int? {
        val quantifier = Regex("\\{\\d+(,\\d*)?\\}")
        var i = 0
        var inClass = false
        while (i < pattern.length) {
            val c = pattern[i]
            when {
                c == '\\' -> i++
                inClass -> if (c == ']') inClass = false
                c == '[' -> { inClass = true; if (pattern.startsWith("^]", i + 1)) i += 2 else if (pattern.startsWith("]", i + 1)) i++ }
                c == '{' -> {
                    val counted = quantifier.matchAt(pattern, i) ?: return i
                    if (i == 0) return i
                    i = counted.range.last
                }
                c == '}' -> return i
            }
            i++
        }
        return null
    }

    @Test fun checkerSeparatesLiteralBracesFromQuantifiers() {
        assertEquals(7, bareBrace("\\{[^}]*}"))
        assertNull(bareBrace("\\{[^}]*\\}"))
        assertNull(bareBrace("[a-f0-9]{64}"))
        assertNull(bareBrace("x{2,}y{1,3}[{}]"))
        assertEquals(0, bareBrace("{a"))
        assertEquals(1, bareBrace("a{b}"))
    }

    @Test fun appPatternsEscapeEveryLiteralBrace() {
        val sources = File("src/main/java").walkTopDown().filter { it.extension == "kt" }.toList()
        assertTrue("run from the app module directory", sources.isNotEmpty())
        val literal = Regex("Regex\\(\"((?:[^\"\\\\]|\\\\.)*)\"")
        var found = 0
        for (file in sources) {
            val source = file.readText(Charsets.UTF_8)
            // Raw strings and toRegex() would escape this scan: keep every pattern in the checked form.
            assertFalse(file.name, source.contains("Regex(\"\"\"") || source.contains("toRegex(") || source.contains("Pattern.compile("))
            for (match in literal.findAll(source)) {
                found++
                val pattern = match.groupValues[1].replace("\\\\", "\\")
                assertNull("${file.name}: $pattern", bareBrace(pattern))
            }
        }
        assertTrue(found >= 5)
    }

    @Test fun overrideBlocksAreStripped() {
        assertEquals("字幕\n下一行", visibleSubtitleText("{\\an8}字幕{\\fs20}\\N下一行"))
    }
}
