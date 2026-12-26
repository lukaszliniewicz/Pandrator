# Next release

- **An assistant can choose any installed speech model at any time.** The models the Manager installed are listed without refreshing the speech service first.
- **A speech model that fails is no longer tried ten times over.** An error that cannot change is tried once, a passage whose end the model cannot find three times, and a full graphics card gets one more try after the models are unloaded, with a message that says what to do.
- **OuteTTS reads very short passages.** With a copied voice, a line such as “Humbug!” took longer than audio.cpp allowed for its length and failed.
- **Supertonic reads German, French and curly quotation marks** instead of failing on them. Your text and captions keep their marks.
- **The first preparation in a new language says what it is doing:** it is building the reading rules, which happens once.
- **Built-in Pocket TTS voices show the language of their package.**
