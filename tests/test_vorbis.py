"""Vorbis selection and native output. Build the native library before running."""

import random
import unittest
from dataclasses import replace
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest.mock import patch

from dsee.dsp import DspError, MediaFacts, Overrides, Session
from dsee.media import MediaInfo, MediaTools
from dsee.prepare import Advanced, Backend, Track
from dsee.settings import Settings


class VorbisTests(unittest.TestCase):
    facts = MediaFacts(44100, 2, 32, 64000, "vorbis")

    def test_measured_levels(self):
        groups = {
            11: (64000, 72000, 80000, 88000, 96000, 104000, 112000, 120000, 128000, 144000),
            13: (160000, 176000, 192000, 208000, 224000, 240000),
            14: (256000, 288000, 320000, 410001, 499821),
        }
        for rate in (44100, 48000):
            for level, rates in groups.items():
                for bps in rates:
                    with self.subTest(rate=rate, bps=bps):
                        facts = replace(self.facts, rate=rate, bit_rate=bps)
                        session = Session(facts, rate*2, 32)
                        self.assertEqual(session.vorbis_table, "vorbis")
                        self.assertEqual(session.level, level - int(rate == 48000))
                        self.assertTrue(session.cfg.f76 and session.cfg.f80)

    def test_intermediate_bitrates_and_boundaries(self):
        groups = {
            11: (64001, 67932, 100000, 145898, 147999),
            13: (148000, 149966, 155932, 168000, 177000, 182779, 191000, 211796, 243999),
            14: (244000, 245966, 247864, 300000, 499820),
        }
        for rate in (44100, 48000):
            for level, rates in groups.items():
                for bps in rates:
                    with self.subTest(rate=rate, bps=bps):
                        facts = replace(self.facts, rate=rate, bit_rate=bps)
                        session = Session(facts, rate*2, 32)
                        self.assertEqual(session.vorbis_table, "vorbis")
                        self.assertEqual(session.level, level - int(rate == 48000))

    def test_unmeasured_uses_native_aac(self):
        for facts in (replace(self.facts, channels=1), replace(self.facts, rate=32000),
                      replace(self.facts, bit_rate_from_container=True),
                      *(replace(self.facts, bit_rate=b) for b in (0, 48000, 63999, 499822, 500000))):
            with self.subTest(facts=facts):
                rate = 96000 if facts.rate == 32000 else 88200
                vorbis = Session(facts, rate, 32)
                aac = Session(replace(facts, codec_name="aac"), rate, 32)
                self.assertEqual(vorbis.vorbis_table, "aac-fallback")
                self.assertEqual((vorbis.level, vorbis.cfg.f76), (aac.level, aac.cfg.f76))
                self.assertEqual(bytes(vorbis.source), bytes(aac.source))

    def test_pcm_matches_experiment_and_manual_wins(self):
        pcm = random.Random(42).randbytes(8192*8)

        def render(facts, **kw):
            s = Session(facts, 88200, 32, overrides=Overrides(**kw))
            return s.feed(pcm) + s.finish()

        aac = replace(self.facts, codec_name="aac")
        auto = render(self.facts)
        forced = render(self.facts, force_aac_table=True)
        self.assertEqual(auto, render(aac, level=11))
        self.assertEqual(forced, render(aac))
        self.assertNotEqual(auto, forced)
        for level in (9, 16):
            self.assertEqual(render(self.facts, level=level, force_aac_table=True), render(aac, level=level))

    def test_cached_analysis_and_reopen(self):
        with TemporaryDirectory() as folder:
            path = Path(folder)/"input.ogg"
            path.touch()
            backend = Backend(MediaTools())
            track = Track(path, 2)
            info = MediaInfo(self.facts, 1, "fltp", "ogg", "", "", "", False)
            with patch("dsee.prepare.probe", return_value=info) as probe:
                for force, table, level in ((False, "vorbis", 11), (True, "aac-forced", 8), (False, "vorbis", 11)):
                    plan = backend.analyze(track, Advanced(force_aac_table=force))
                    self.assertEqual(plan.info.facts.codec_name, "vorbis")
                    self.assertEqual((plan.vorbis_table, plan.display_level), (table, level))
                    self.assertIsNone(plan.warning)
                    self.assertEqual(plan.open_session().level, level)
                probe.assert_called_once()
            backend.clear()
            with patch("dsee.prepare.probe", return_value=replace(info, facts=replace(self.facts, bit_rate=182779))):
                plan = backend.analyze(track)
                self.assertEqual(plan.display_level, 13)
                self.assertIsNone(plan.warning)
                self.assertEqual(backend.analyze(track, Advanced(force_aac_table=True)).display_level, 11)
            backend.clear()
            with patch("dsee.prepare.probe", return_value=replace(info, facts=replace(self.facts, bit_rate=63999))):
                plan = backend.analyze(track)
                self.assertTrue(plan.processable)
                self.assertIn("AAC", plan.warning or "")
                self.assertIsNone(backend.analyze(track, Advanced(force_aac_table=True)).warning)

    def test_preferences(self):
        with TemporaryDirectory() as folder:
            path = Path(folder)
            self.assertFalse(Settings.load(path).force_aac_table)
            Settings(advanced=True, force_aac_table=True).save(path)
            stored = Settings.load(path)
            self.assertEqual(stored.options(), Advanced(force_aac_table=True))
            stored.advanced = False
            self.assertIsNone(stored.options())

    def test_opus_not_mapped_by_container(self):
        with self.assertRaisesRegex(DspError, "fill_source rc=4"):
            Session(replace(self.facts, codec_name="opus"), 88200, 32, overrides=Overrides(force_aac_table=True))
