# Audit Penamaan Karakter — Generate Karakter Polya AI (Movie AI Producer)

Tanggal audit: 2026-12-16 · Scope: `MovieAIProducer/` (producer.apologetics.com / producer.apologets.com)
Metode: penelusuran kode frontend→backend→engine→LLM, plus bukti empiris dari DB produksi lokal
(`data/movieai.db`, 31 baris `characters`).

## Jawaban singkat

Nama karakter **bukan** diambil dari hardcoded array di jalur utama. Jalur utama
(Generate Cast / Add 1 / Regenerate) memanggil LLM Polya Screenwriter. Tetapi nama
yang berulang dengan tepat (`Jareth Thorne`, `Vespera Vane`, `Orin Weaver-Born`,
`Maren Kross`, `Kiran Brightshield`, `Soren Ashwood`, `Bram Hollowed`) adalah
**verbatim** daftar di dalam system prompt, berjalan pada temperature rendah
tanpa memori nama lintas-project, tanpa validasi anti-duplikasi di normalizer,
dan tanpa langkah penalaran lakon→nama. Ada juga dua pool statis kecil di jalur
fallback yang ikut menayangkan nama template bila LLM gagal/kosong.

## 1. Peta alur (frontend → backend → LLM)

| Tahap | Lokasi | Peran untuk penamaan |
|---|---|---|
| UI tombol/modal | `frontend/src/components/bible/CharacterMatrixTab.tsx:602-699, 5609-5860` | Hanya memicu API (`preferred_count`, `preferred_role`, `preserve_role`, directive bebas). Frontend **tidak mengarang nama apa pun** (tidak ada daftar nama di frontend). |
| API client | `frontend/src/lib/api.ts:1802, 1817, 1833, 1908` | `generate-cast`, `generate-one`, `{id}/regenerate`, `auto-generate`. |
| Endpoint cast | `backend/app/api/v1/bible.py:1439-1597` `generate_cast_endpoint` | Bangun `ProjectNarrativeContext` (**tanpa** `characters=`, baris 1468), panggil engine, simpan verbatim ke DB. `replace_existing=true` (dikirim UI, `CharacterMatrixTab.tsx:642`) menghapus cast lama dulu (baris 1492-1495) — nama lama bahkan tidak tersedia untuk dihindari. |
| Endpoint single | `bible.py:1600-1737` `generate_one_character_endpoint`; `bible.py:1740-...` `regenerate_character_endpoint` | Mengirim nama sibling dalam **project yang sama** sebagai anti-duplikasi (baris 1612-1615, 1765-1768). Tidak ada pemeriksaan lintas-project. |
| Endpoint auto (form manual) | `bible.py:5124-5258` `auto_generate_character_endpoint` | Panggil `engine.auto_generate_character(...)` dengan `existing_names` project itu; bila LLM gagal/kosong, jatuh ke `_procedural_character_generator` (baris 5206-5214, 5234-5242). |
| Engine | `backend/app/domain/screenwriter.py` `PolyaScreenwriterEngine` | `generate_cast_ensemble` :1985, `generate_one_character` :2098, `regenerate_single_character` :2168, `auto_generate_character` :2745. Semua berakhir di `_call_llm` :1708. |
| Normalizer | `screenwriter.py:2430-2579` `_normalize_cast_ensemble`, `_normalize_single_character` | Nama dari LLM diterima **verbatim** (baris 2498). Hanya bila kosong/`"Character ..."` diganti dari pool statis 12×10 (baris 2501-2503). Tidak ada penolakan nama duplikat. |
| Konteks cerita | `screenwriter.py:1160-1362` `extract_project_narrative_context` | Menyediakan `title`, `synopsis/logline`, `genre_tone`, `world_setting`, style, env/props. Wajib title+synopsis (baris 1187-1190). |
| Model & sampling | `backend/app/core/config.py:145-171`; `screenwriter.py:1513-1547, 1729-1744` | Lihat §2.3. |

## 2. Mekanisme penamaan: dinamis LLM, tetapi terkunci oleh prompt + sampling

### 2.1 Jalur utama memang LLM (bukan array)

Ketiga fungsi cast (`screenwriter.py:2095, 2165, 2240`) memanggil
`await self._call_llm(messages)` dengan system prompt
`POLYA_SCREENWRITER_SYSTEM_PROMPT` (:1396-1434) dan user prompt berisi sinopsis,
genre, world, style. Nama datang dari field JSON `name` yang ditulis LLM
(skema :2044, :2140, :2221). Jadi secara arsitektur ini "dinamis". Masalahnya
adalah isi prompt dan parameternya.

### 2.2 Root cause #1 — System prompt literally mencantumkan nama yang berulang

`screenwriter.py:1425-1429`:

```
FACTION & ROLE LOCKING (STRICT):
1. Fugitive/Protector Faction: 'Jareth Thorne', 'Orin Weaver-Born', 'Maren Kross',
   'Kiran Brightshield', 'Soren Ashwood', 'Bram Hollowed'.
2. Pursuer/Antagonist Faction: 'Vespera Vane'.
```

Blok ini dimaksudkan untuk continuity dialog (scene generation), tetapi
`POLYA_SCREENWRITER_SYSTEM_PROMPT` yang sama dipakai untuk **penciptaan cast**
(`generate_cast_ensemble` baris 2091). Model secara harfiah menyalin daftar itu
sebagai cast baru. Ini diperparah kontradiksi internal: baris 1415 melarang
nama stok `'Kaelen', 'Thorne', 'Vane', 'Vance', 'Lyra', 'Cipher'`, dan baris 1426
memerintahkan nama bermuatan Thorne/Vane di bawahnya. Contoh banned-name di
system prompt juga ikut mem-prime token tersebut.

Bukti DB (`data/movieai.db`): tiga project berbeda berbagi himpunan yang sama
persis, termasuk project sci-fi rig lepas pantai yang menerima nama fantasy:

| Project | Nama yang muncul |
|---|---|
| Wandering: The Last Awakening (2026-12-13) | Jareth Thorne, Vespera Vane, Kiran Brightshield, Orin Weaver-Born, Maren Kross, Bram Hollowed, Soren Ashwood |
| Deep Protocol: Zero Hour (2026-12-15) | Marcus Cole, Vespera Vane, Orin Weaver-Born, Maren Kross, Kiran Brightshield, Bram Hollowed |
| The Day Wandering Vanished Forever (2026-12-16) | Orin Weaver-Born, Vespera Vane, Jareth Thorne, Kiran Brightshield, Soren Ashwood, Bram Hollowed |

Sebagai kontrol: project *Rise of Deep: Beyond the Veil* (2026-12-12) mendapat
nama segar (`Dr. Tamsin Halloway`, `Vasken Korda`, `Dr. Mirela Vancea`,
`Jonas Sola`, `Dr. Aris Thorne`) — LLM mampu menamai secara baru; setelah blok
faction-lock aktif, nama justru menyalin daftar. (`Marcus Cole` pada Deep
Protocol sebagian sahih: logline/treatment project itu sendiri menyebut nama
tersebut, jadi LLM mengekstraknya dari sinopsis — lihat §3.)

Gejala downstream: `backend/app/domain/audio_script.py:19-36` bahkan
meng-hardcode peta `kiran→Kiran Brightshield`, `vespera→Vespera Vane`, dst.
sebagai "single source of truth" resolusi nama — sistem di sekitarnya ikut
terkunci pada tujuh nama itu.

### 2.3 Root cause #2 — Temperature 0.3 + model lite untuk tugas kreatif bernama

Ketiga fungsi cast memanggil `_call_llm(messages)` **tanpa argumen `phase`**
(baris 2095, 2165, 2240; juga `auto_generate_character` baris 2821). Akibatnya
(`screenwriter.py:1519-1528, 1730`): temperature = `PHASE_TEMPERATURES["default"]`
= **0.3**, dan model = `screenwriter_llm_model` = `gemini/gemini-3.5-flash-lite`
(`config.py:146`). Komentar kode sendiri (:1513-1518) menyatakan phase default
0.3 dipertahankan untuk "auxiliary paths (cast, world, rules)" — padahal cast
adalah tugas kreatif divergen. Bandingkan treatment: phase `treatment`,
temperature 0.7, model `geminis` (`config.py:161`). Payload `_call_llm`
(:1737-1744) juga tidak mengirim `seed` maupun frequency/presence penalty.
Hasilnya: prompt yang nyaris sama (judul/sinopsis mirip, system prompt sama)
pada temperatur rendah menghasilkan nama yang nyaris deterministik lintas-run
dan lintas-project.

### 2.4 Root cause #3 — Tidak ada memori nama lintas-project/run

- `generate-cast`: context dibangun tanpa `characters=` (`bible.py:1468`) dan
  endpoint tidak menanyakan nama lama sama sekali. Setiap klik Generate Cast
  buta terhadap nama yang pernah dihasilkan.
- `generate-one`/`regenerate`: anti-duplikasi hanya terhadap sibling dalam
  project yang sama (`screenwriter.py:2128-2133, 2209-2215`). Baik untuk
  konsistensi internal, nol untuk variasi lintas-project.
- `_normalize_cast_ensemble` (:2430-2489) menerima nama apa adanya; tidak ada
  pemeriksaan bentrok dengan sibling, daftar terlarang, atau run sebelumnya,
  dan tidak ada retry korektif untuk penamaan (retry yang ada di `_call_llm`
  hanya untuk JSON tidak ter-parse).

### 2.5 Pool statis di jalur fallback (bukan penyebab utama DB, tetap nyata)

1. `_normalize_single_character` (`screenwriter.py:2501-2503`): hanya bila nama
   LLM kosong/placeholder — `[Cael, Rian, Dara, Zephyr, Aura, Kiran, Talon,
   Vesper, Soran, Mira, Ren, Tariq] × [Voss, Sanjaya, Zhao, ...]` (120 kombinasi,
   dipilih via hash `title+genre+time_ns`). Kecil dan mudah terasa template,
   tetapi tidak menjelaskan bukti DB di §2.2.
2. `_procedural_character_generator` (`bible.py:5037-5121`), hanya untuk
   endpoint `auto-generate` (form buat karakter manual) bila LLM gagal timeout
   90 dtk / mengembalikan kosong (:5196-5214). Pool per-keyword genre:
   Nusantara (`Baskara, Aditya, Dewi, ... × Suryanegara, Pradana, ...`),
   Jepang, cyber, noir, comedy, fantasy, default — masing-masing hanya 8-10
   nama depan × 6-9 marga (:5051-5075), dipilih via hash. Bio/visual fallback
   juga template tetap ("33 years old... scar across the left cheekbone...
   charcoal tactical blazer", :5109-5114). Jalur cast utama **tidak** punya
   fallback prosedural — ia melempar 502 (`bible.py:1480-1485`), yang benar.

## 3. Evaluasi kesesuaian nama dengan lakon & sifat

**Kesimpulan: belum ada mekanisme yang mengikat nama ke lakon/sifat. Yang ada
hanya satu kalimat imbauan generik.**

1. **Urutan skema terbalik untuk penalaran.** Pada `generate_cast_ensemble`
   (:2040-2088) field `name` adalah field pertama; `narrative_summary`
   (fungsi dramatik, 1-2 kalimat), `voice_dna_profile`, dan states menyusul.
   Model dipaksa menulis nama **sebelum** sifat/desire/flaw karakter
   dirumuskan. Tidak ada field `name_rationale`/etimologi, tidak ada field
   traits/flaw/desire/origin untuk mendasari nama.
2. **Mandat penamaan hanya satu baris.** Cast: "7. DIVERSE & AUTHENTIC NAMING:
   ... Do not reuse generic archetype names." (:2037) + placeholder skema
   "Culturally authentic character name matching setting" (:2044). System
   prompt baris 1415 serupa. Tidak ada instruksi: bahasa/fonologi nama mengikuti
   `world_setting`/etnisitas/era/kelas karakter; kontras fonetik antar-ensemble;
   aturan gelar (Dr./Lord); atau turunan makna nama dari sifat.
3. **Konteks yang sampai ke model bersifat proyek, bukan karakter.** User prompt
   membawa title, synopsis, genre, style, world, env/props summary, continuity
   rules (:2010-2024). Blok Voice RAG (`_fetch_voice_rag_block`, :1924-1983)
   selalu kosong pada jalur cast karena `context.cast_characters` tidak diisi
   (endpoint tidak passing `characters=`), dan isinya pun hanya untuk karakter
   yang sudah ada. Jadi "sifat" yang bisa menjadi dasar nama tidak pernah
   diartikulasikan sebelum penamaan — nama dan sifat sama-sama karangan
   satu-tembakan LLM.
4. **Yang sudah baik (parsial):**
   - `generate-one` (:2133) dan `regenerate` (:2214-2215) memiliki aturan
     anti-duplikasi sibling yang eksplisit di prompt — efektif untuk internal
     satu project, bukan untuk variasi lintas-project.
   - `auto_generate_character` (:2797, :2809-2814) meneruskan
     `existing_names` + draft role/bio dari form manual, dan memakai system
     prompt sendiri (:2783-2788) **tanpa** faction-lock. Ini jalur penamaan
     paling bersih yang ada — tetapi tetap satu baris mandat nama, dan
     terdegradasi ke pool prosedural bila LLM gagal.
   - Konsistensi berbasis sinopsis: bila sinopsis/logline sudah menyebut nama
     (mis. treatment *Deep Protocol* menyebut "Marcus Cole"), cast mewarisinya.
     Itu diinginkan untuk kontinuitas satu project; efek sampingnya nama yang
     sama beredar antar-project turunan (mis. varian "(Recovery)").
5. **Tidak ada jejak audit penamaan.** Endpoint cast tidak menyimpan
   model/temperature/sumber nama ke `sheet_metadata` (hanya
   `source: polya_ai_screenwriter` + rationale, `bible.py:1504-1509`), padahal
   engine sudah melacak `last_call_provenance` (:1506-1511, :1731-1736) dan
   endpoint scenes membacanya (`scenes.py:2922`). Tanpa provenance, repetisi
   tidak teramati secara sistematis.

## 4. Root cause (peringkat dampak)

1. **Faction-lock di system prompt dibagikan ke jalur kreasi cast**
   (`screenwriter.py:1425-1429` + :2091) — LLM menyalin tujuh nama verbatim,
   terbukti di DB lintas tiga project dan lintas genre.
2. **Sampling tidak kreatif**: semua jalur cast memakai phase `default`
   (temperature 0.3, model flash-lite, tanpa seed/penalty) — "auxiliary"
   untuk tugas yang seharusnya divergen.
3. **Tanpa memori & tanpa penegakan**: tidak ada daftar nama terlarang
   lintas-run/project yang diteruskan ke prompt; normalizer tidak menolak
   nama duplikat; retry hanya untuk sintaks JSON.
4. **Nama dihasilkan sebelum sifat**: urutan skema + mandat satu baris membuat
   nama tidak dapat mencerminkan lakon/sifat (tidak ada rantai traits→name).
5. **Fallback pool kecil** di dua tempat (`screenwriter.py:2501-2503`,
   `bible.py:5051-5075`) — menerangi nama template bila LLM gagal/kosong di
   jalur auto-generate; bukan penyebab bukti DB utama.

Contoh banned-name di prompt (:1415, :2786) adalah kontributor kecil yang
ironis: token yang dilarang justru di-prime (`Dr. Aris Thorne`, `Vespera Vane`).

## 5. Rekomendasi perbaikan

### P0 — Hentikan penyalinan nama (perubahan kecil, dampak langsung)

1. **Keluarkan faction-lock dari jalur kreasi.** Di
   `generate_cast_ensemble`/`generate_one_character`/`regenerate_single_character`
   gunakan system prompt cast khusus (atau pangkas blok :1425-1429). Blok
   faction/role-lock pindahkan ke jalur scene/dialogue, dan di sana isi namanya
   **dinamis** dari `context.cast_characters` yang sudah punya
   `_format_cast_continuity_context` (:2598-) — jangan hardcode tujuh nama.
   Bersihkan juga peta nama keras di `audio_script.py:19-36` (turunkan dari
   cast DB).
2. **Phase cast khusus.** Tambahkan `PHASE_TEMPERATURES["cast"] = 0.85` dan
   routing model kreatif (kelas `geminis`, setara `screenwriter_model_treatment`
   di `config.py:161`), lalu panggil `self._call_llm(messages, phase="cast")`
   pada baris 2095/2165/2240/2821. Mulai dari 0.85, bukan 1.0: output cast
   besar (5-8 karakter × 5 states) sensitif JSON rusak — retry parse yang ada
   (`_call_llm`, attempts=2) dan `_clean_and_parse_json` menjadi jaring
   pengamannya. Bila provider 9Router/Gemini mendukung, tambahkan
   `seed` acak per-request; penalty frekuensi hanya bila terbukti dihormati,
   jangan diasumsikan.
3. **Daftar terlarang dinamis.** Di `generate_cast_endpoint`, query nama
   karakter terakhir (mis. 100 nama terakhir milik user, lintas project) dan
   teruskan sebagai `forbidden_names` ke engine; tulis di user prompt:
   "DO NOT USE these names (already used in this user's productions): ...".
   Untuk `generate-one`/`regenerate`, sibling yang ada sudah diteruskan —
   tinggal tambahkan himpunan lintas-project yang sama.

### P1 — Ikat nama ke lakon & sifat (prompt engineering)

4. **Balik urutan penalaran di skema.** Minta per karakter:
   `role` → `core_traits {desire, flaw, secret}` → `origin {culture, era, class}`
   → `naming_tradition` (bahasa/fonologi/gaya gelar yang dipakai dunia itu) →
   `name_rationale` (1 kalimat: makna/bunyi nama sejalan dengan sifat apa) →
   baru `name`, lalu `narrative_summary`/`base_visual_prompt`/`voice_dna_profile`.
   Simpan `origin`+`name_rationale` ke `sheet_metadata` agar UI bisa
   menampilkan alasan nama.
   Alternatif dua-langkah yang lebih kuat: call-1 merancang kartu lakon tanpa
   nama; call-2 menamai dari kartu + world + forbidden list. Langkah tunggal
   di atas sudah cukup sebagai tahap pertama.
5. **Aturan kontras ensemble.** Tambahkan mandat: nama dalam satu ensemble
   harus berbeda fonetik (tidak berbagi suku kata depan/belakang yang sama),
   gelar hanya bila peran/origin membenarkannya, dan nama antagonis tidak
   boleh "berbunyi heroik" secara kontradiktif, dst.
6. **Penegakan di normalizer + satu retry korektif.** Di
   `_normalize_cast_ensemble`, bila nama bentrok dengan `forbidden_names`/
   sibling/nama dalam ensemble yang sama, lakukan satu panggilan ulang
   terarah berisikan nama pelanggar + alasan, alih-alih menerima verbatim
   (:2498) atau mengganti diam-diam dari pool (:2501-2503). Ganti pool
   fallback itu dengan retry-then-fail, atau minimal kunci pool per
   `world_setting`/genre dan saring terhadap sibling.
7. **Cabut contoh banned-name dari system prompt.** Daftar larangan yang
   bersifat data (nama yang sudah pernah dipakai) harus hidup di user prompt
   (butir P0-3), bukan berupa contoh nama di system prompt yang mem-prime
   token yang sama. Sisakan aturan generiknya saja.

### P2 — Fallback & observabilitas

8. **Perbaiki `_procedural_character_generator`** (`bible.py:5051-5075`):
   perluas pool secara substansial atau ganti pemilihan per-keyword-substring
   dengan pencocokan `style_family`/world yang sudah tersedia; variasikan
   bio/visual pula (saat ini selalu "33 tahun, bekas luka pipi kiri, blazer
   charcoal", :5109-5114) berdasarkan role draft. Tambahkan counter/log
   terstruktur setiap fallback prosedural terpakai, agar frekuensinya
   terukur — saat ini hanya `logger.warning` pada jalur auto-generate
   (:5204) dan tidak ada telemetri sama sekali di jalur cast.
9. **Simpan provenance penamaan**: di ketiga endpoint cast, tulis
   `engine.last_call_provenance` (model, temperature, phase) + `forbidden_names`
   yang dipakai ke `sheet_metadata`, meniru pola `scenes.py:2922`.

### Rencana verifikasi (setelah P0+P1)

- Unit: mock `_call_llm` mengembalikan nama dari forbidden list → normalizer
  meminta retry korektif; nama segar lolos tanpa retry.
- Integrasi: jalankan generate-cast dua kali pada sinopsis yang sama; asersi
  irisan himpunan nama = 0 terhadap forbidden list dan Jaccard antar-run
  rendah; tidak ada satupun dari tujuh nama faction-lock muncul kecuali
  terbawa sinopsis.
- Regresi: `tests/api/test_polya_character_screenwriter.py` (saat ini
  me-mock engine di :189-192, sehingga tidak menguji prompt/sampling sama
  sekali — tambahkan test yang mengassert `phase="cast"` dan isi forbidden
  prompt) dan `tests/api/test_master_blueprint_presets.py:169-173`.

## 6. Indeks file yang relevan

- `frontend/src/components/bible/CharacterMatrixTab.tsx` — UI pemicu (tidak menamai).
- `frontend/src/lib/api.ts:1802-1912` — client endpoint cast/single/auto.
- `backend/app/api/v1/bible.py:1439-1737` — endpoint cast & single.
- `backend/app/api/v1/bible.py:5037-5258` — generator prosedural + auto-generate.
- `backend/app/domain/screenwriter.py:1160-1362` — `extract_project_narrative_context`.
- `backend/app/domain/screenwriter.py:1396-1434` — `POLYA_SCREENWRITER_SYSTEM_PROMPT` (akar masalah).
- `backend/app/domain/screenwriter.py:1460-1547` — engine, `PHASE_TEMPERATURES`, routing model.
- `backend/app/domain/screenwriter.py:1708-1760` — `_call_llm`.
- `backend/app/domain/screenwriter.py:1985-2242` — generate cast/one/regenerate.
- `backend/app/domain/screenwriter.py:2430-2579` — normalizer + pool fallback nama.
- `backend/app/domain/screenwriter.py:2745-2821` — `auto_generate_character`.
- `backend/app/domain/audio_script.py:19-36` — peta nama hardcode downstream.
- `backend/app/core/config.py:145-171` — model LLM & routing per phase.
- `tests/api/test_polya_character_screenwriter.py` — tes yang ada (mock engine).
