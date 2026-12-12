"""D3: Piper erzeugt aus deutschem Text gültiges WAV. Läuft im Container (dort liegt das Stimmmodell)."""
import io, os, unittest, wave

import app

MODEL = os.environ.get("VOICE_MODEL", app.DEFAULT_MODEL)


# In CI erzwungen (REQUIRE_CONTAINER_TESTS=1), damit ein fehlendes Modell nicht als „übersprungen“ durchrutscht
@unittest.skipUnless(os.path.exists(MODEL) or os.environ.get("REQUIRE_CONTAINER_TESTS"), "Stimmmodell fehlt – Test läuft im Container")
class PiperTest(unittest.TestCase):
    def test_german_wav(self):
        wav = app.piper_synth(MODEL)("Essen ist fertig, bitte kommt runter in die Küche.")
        with wave.open(io.BytesIO(wav)) as w:
            self.assertEqual((w.getnchannels(), w.getsampwidth()), (1, 2))
            self.assertGreater(w.getnframes() / w.getframerate(), 0.5)


if __name__ == "__main__":
    unittest.main()
