"""Thinning a long chat stream: what is dropped, what never is, and that the library reads the same answer."""
import unittest

from fakes import CHAT_END, CHAT_MARK, CHAT_SNAPS, CHAT_STREAM, CHAT_WORDS, chat_frame, chat_snapshot
from notebooklm._web.rows.chat_stream import parse_streaming_chat_response

from notebooklm_chrome_mcp.chrome_http import THIN_AFTER, Snapshots

LIMIT = 20000


def thinned(data, cut, limit):
    got = Snapshots(limit)
    for i in range(0, len(data), cut):
        got.feed(data[i:i + cut])
    return got.body(), got.dropped


def frames(data):
    out, lines, i = [], data.split(b"\n"), 0
    while i < len(lines):
        if lines[i].isdigit() and i + 1 < len(lines):
            out.append(lines[i + 1])
            i += 1
        i += 1
    return out


class Thinning(unittest.TestCase):
    def test_keeps_the_last_snapshot_and_the_bookkeeping(self):
        self.assertLessEqual(THIN_AFTER, 32 << 20)
        body, dropped = thinned(CHAT_STREAM, 4096, LIMIT)
        self.assertTrue(body.startswith(b")]}'\n\n" + CHAT_SNAPS[0]))
        self.assertTrue(body.endswith(CHAT_SNAPS[-1] + CHAT_END))
        self.assertLessEqual(len(body), LIMIT + 2 * len(CHAT_SNAPS[-1]) + len(CHAT_MARK) + len(CHAT_END))
        self.assertGreaterEqual(dropped, 50)
        whole, left, at = frames(CHAT_STREAM), frames(body), 0
        self.assertIn(CHAT_MARK.split(b"\n")[1], left)
        for frame in left:
            self.assertIn(frame, whole[at:])
            at = whole.index(frame, at) + 1

    def test_result_does_not_depend_on_how_the_stream_is_cut(self):
        body, _ = thinned(CHAT_STREAM, 4096, LIMIT)
        for cut in (7, 1000, len(CHAT_STREAM)):
            self.assertEqual(thinned(CHAT_STREAM, cut, LIMIT)[0], body)
        head = CHAT_STREAM[:30000]
        self.assertEqual(thinned(head, 1, 2000), thinned(head, len(head), 2000))

    def test_short_answer_is_byte_for_byte(self):
        self.assertEqual(thinned(CHAT_STREAM, 4096, len(CHAT_STREAM)), (CHAT_STREAM, 0))
        self.assertEqual(thinned(CHAT_STREAM[:5000], 7, None), (CHAT_STREAM[:5000], 0))

    def test_short_final_snapshot_does_not_drop_the_longest(self):
        grown = [chat_snapshot(" ".join(CHAT_WORDS[:i + 1])) for i in range(len(CHAT_WORDS))]
        final = chat_snapshot("shorter", True)
        body, _ = thinned(b")]}'\n\n" + b"".join(grown) + final + CHAT_END, 4096, LIMIT)
        self.assertIn(grown[-1], body)
        self.assertTrue(body.endswith(final + CHAT_END))

    def test_other_data_is_never_dropped(self):
        other = b"".join(b"line %d\n" % i for i in range(3000)) + b"".join(chat_frame('[["di",%d]]' % i) for i in range(3000))
        self.assertEqual(thinned(other, 4096, 1000), (other, 0))

    def test_library_reads_the_same_answer(self):
        body, dropped = thinned(CHAT_STREAM, 4096, LIMIT)
        full, thin = (parse_streaming_chat_response(s.decode()) for s in (CHAT_STREAM, body))
        self.assertGreater(dropped, 0)
        self.assertEqual(full.answer, " ".join(CHAT_WORDS))
        self.assertEqual((thin.answer, thin.conversation_id, thin.turn_key),
                         (full.answer, full.conversation_id, full.turn_key))


if __name__ == "__main__":
    unittest.main()
