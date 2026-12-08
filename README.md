# Local YouTube Downloader (`ytb-dwnldr`)

Yerel bilgisayarda (`localhost`) çalışan, mevcut `yt-dlp.exe` ve `ffmpeg.exe` ikili dosyalarını kullanan hafif, hızlı ve sıfır derleme (zero-build) gerektiren web tabanlı YouTube video ve ses indirici.

## Özellikler

- **Video ve Ses İndirme:** En iyi kalite MP4, 1080p, 720p, 480p veya yüksek kaliteli MP3 dönüşümü.
- **Otomatik Video Önizleme:** Bağlantı yapıştırıldığında kapak görseli, video başlığı, kanal adı ve süre bilgisini otomatik getirir.
- **Canlı İlerleme Takibi (SSE):** İndirme yüzdesini, hızını, kalan süreyi ve FFmpeg birleştirme aşamasını anlık olarak gösterir.
- **Oynatma Listesi (Playlist) Desteği:** Tek tıkla tüm oynatma listesini tek bir `.zip` arşivi olarak indirir.
- **Doğrudan Tarayıcıya Aktarım:** Geçici dizinde işlenen dosyayı tamamlandığı anda tarayıcının varsayılan İndirilenler klasörüne aktarır ve geçici dosyaları otomatik temizler.
- **Tek Tıkla Güncelleme:** Arayüz üzerinden `yt-dlp.exe -U` komutunu çalıştırarak aracı güncel tutar.

## Klasör Yapısı

```text
ytb-dwnldr/
├── static/
│   └── index.html       # Tek sayfalık web arayüzü
├── yt-dlp/              # Harici çalıştırılabilir dosyalar (repo dışı)
│   ├── yt-dlp.exe
│   ├── ffmpeg.exe
│   ├── ffplay.exe
│   └── ffprobe.exe
├── baslat.bat           # Tek tıkla sunucuyu ve tarayıcıyı başlatma betiği
├── main.py              # FastAPI sunucusu ve süreç yöneticisi
├── requirements.txt     # Python bağımlılıkları
├── .gitignore
└── README.md
```

## Kurulum

1. **Depoyu klonlayın veya ZIP olarak indirin:**

   ```bash
   git clone [https://github.com/kullanici-adiniz/ytb-dwnldr.git](https://github.com/kullanici-adiniz/ytb-dwnldr.git)
   cd ytb-dwnldr
   ```

2. **Python sanal ortamını oluşturun ve bağımlılıkları yükleyin:**

   ```powershell
   python -m venv venv
   .\venv\Scripts\Activate.ps1
   pip install -r requirements.txt
   ```

   _(PowerShell script izni hatası alırsanız önce `Set-ExecutionPolicy -ExecutionPolicy RemoteSigned -Scope CurrentUser` komutunu çalıştırabilir veya klasik CMD üzerinden `venv\Scripts\activate.bat` kullanabilirsiniz.)_

3. **Gerekli `.exe` dosyalarını `yt-dlp/` klasörüne ekleyin:**
   - [yt-dlp Releases](https://github.com/yt-dlp/yt-dlp/releases) sayfasından `yt-dlp.exe` dosyasını indirin.
   - [FFmpeg Builds](https://www.gyan.dev/ffmpeg/builds/) sayfasından güncel sürümü indirip arşiv içindeki `bin/` klasöründe yer alan `ffmpeg.exe`, `ffplay.exe` ve `ffprobe.exe` dosyalarını çıkarın.
   - İndirdiğiniz bu 4 dosyayı proje dizinindeki `yt-dlp/` klasörünün içine yerleştirin.

## Kullanım

1. **Uygulamayı Başlatın:**
   - **Hızlı Başlatma (Önerilen):** Proje klasöründeki **`baslat.bat`** dosyasına çift tıklayın; yerel sunucu arka planda otomatik olarak başlatılacak ve uygulama varsayılan tarayıcınızda (`http://127.0.0.1:8000`) doğrudan açılacaktır.
   - **Terminal Üzerinden:** Alternatif olarak proje ana dizinindeyken (`venv` aktifken) `uvicorn main:app --port 8000` komutunu çalıştırıp tarayıcıdan `http://127.0.0.1:8000` adresine gidebilirsiniz.

2. **Video veya Ses İndirin:**
   - İndirmek istediğiniz YouTube video veya oynatma listesi bağlantısını kutuya yapıştırın (önizleme otomatik yüklenecektir).
   - Açılır menüden istediğiniz video çözünürlüğünü (MP4) veya ses formatını (MP3) seçin.
   - **İndir** butonuna basın; işlem tamamlandığında dosya otomatik olarak tarayıcınızın İndirilenler klasörüne kaydedilecektir.

## Yasal Uyarı

Bu proje kişisel kullanım ve eğitim amacıyla geliştirilmiştir. İndirilen içeriklerin telif hakkı kurallarına ve ilgili platformun kullanım koşullarına uygunluğu kullanıcının sorumluluğundadır.
