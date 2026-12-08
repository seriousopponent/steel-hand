# Steel Hand

![Claude bir Linux masaüstünde LibreOffice Calc'te küçük bir harcama tablosu ve pasta grafik oluşturuyor; ekranın üstünde Steel Hand göstergesi ve Durdur düğmesi görünüyor](docs/demo.gif)

Steel Hand, Linux için bir bilgisayar kullanımı (computer-use) MCP sunucusudur (stdio). Bir yapay
zekâ istemcisinin gerçek masaüstünüzü görmesini ve denetlemesini sağlar: ekran görüntüsü, fare,
klavye, pano, pencereler ve uygulama başlatma. Yapay zekâ çalışırken ekranda bir gösterge belirir
ve size bir Durdur düğmesi sunar.

Desteklenen istemciler: Claude Code (CLI), Claude Desktop ve Codex CLI / ChatGPT masaüstü uygulaması.

pip bağımlılığı yoktur: Python 3 standart kütüphanesi ile sistemin PyGObject ve pycairo paketleri
(`python3-gi`, `python3-cairo`) yeterlidir. Desteklenen işlemci mimarileri: x86_64 ve aarch64.

[English README](README.md)

## İçindekiler

1. [Nasıl çalışır](#nasıl-çalışır)
2. [Yapay zekâ çalışırken ne görürsünüz](#yapay-zekâ-çalışırken-ne-görürsünüz)
3. [Desteklenen ortamlar](#desteklenen-ortamlar)
4. [Gereksinimler](#gereksinimler)
5. [Kurulum / kaldırma](#kurulum)
6. [Araçlar](#araçlar)
7. [Yapılandırma](#yapılandırma-ortam-değişkenleri)
8. [Çoklu monitör kalibrasyonu](#çoklu-monitör-kalibrasyonu)
9. [Güvenlik](#güvenlik)
10. [Sorun giderme](#sorun-giderme)
11. [Sınırlamalar](#sınırlamalar)
12. [Geliştirme](#geliştirme)

## Nasıl çalışır

- Girdi arka uçları:
  - `uinput` (`/dev/uinput` yazılabilir olduğu sürece varsayılan): çekirdek üzerinden (ham ioctl,
    kütüphane yok) sanal fare ve klavye aygıtları oluşturulur. Fare mutlak konumlu bir aygıttır;
    Wayland'da da X11'de de çalışır ve birleştirici (compositor) olayları gerçek donanımdan gelmiş
    gibi işler.
  - `xtest` (yalnızca X11 oturumlarında, `/dev/uinput`'a erişim yokken yedek): libX11/libXtst
    (ctypes) üzerinden X11 XTEST. Kök pencere koordinatları tam doğrudur, tekerlek yalnızca tam
    adımlarla döner. Wayland'da asla seçilmez, çünkü orada XTEST yalnızca XWayland istemcilerine
    ulaşır.
  - `STEELHAND_INPUT_BACKEND=uinput|xtest` birini zorlar. Selftest hangisinin etkin olduğunu yazar.
- Yazma, klavye düzenine duyarlıdır: klavye düzeni libxkbcommon ile (ctypes üzerinden) derlenir ve
  her karakter, sizin düzeninizde onu üreten tuş basışlarına çevrilir; ölü tuş (dead key) birleşimleri
  dahildir. Düzenin üretemediği karakterler panoya konup yapıştırılır (bkz.
  [Klavye düzenleri ve yazma](#klavye-düzenleri-ve-yazma)).
- İşaretçi: hedefine yumuşak bir hareketle kayar (kısa mesafelerde yaklaşık 0,12 sn, ekranı boydan
  boya geçerken yaklaşık 0,45 sn) ve gerçek imlecin o anki konumundan başlar; yani fareyi kendiniz
  oynattıysanız imleç eski yere ışınlanmaz. Ayrı tıklama eylemleri arasında en az 550 ms bırakılır,
  böylece çift tıklamaya dönüşmezler.
- Ekran görüntüleri: oturum türüne ve masaüstüne göre bir arka uç zinciri denenir ve ilk çalışan
  hatırlanır: XDG masaüstü portalı, `gnome-screenshot`, GNOME Shell D-Bus, `spectacle`, `grim`,
  `cosmic-screenshot`, libX11 üzerinden (ctypes) yerel X11 yakalama ve X11 araçları `import`,
  `scrot`, `maim`, `xfce4-screenshooter`. Yalnızca X11'e özgü araçlar Wayland oturumunda
  kullanılmaz; Wayland'da bir masaüstünün kendi aracı yalnızca o masaüstünde kullanılır
  (gnome-shell çalışan GNOME'da `gnome-screenshot`, KDE'de `spectacle`, COSMIC'te
  `cosmic-screenshot`). Her arka ucun kısa bir zaman aşımı, tüm zincirin ortak bir süre bütçesi
  vardır; başarılı olamayacak bir yakalama saniyeler içinde başarısız olur ve hata, denenen her
  arka ucu ve neden başarısız olduğunu söyler. Görüntüler en uzun kenar en fazla 1568 piksel olacak şekilde küçültülür
  (yapılandırılabilir) ve JPEG olarak döner; modelin koordinatları bu görüntünün pikselleridir ve
  tam ekrana geri eşlenir. Her yakalamadan önce ekrandaki gösterge kendini gizler; model onu hiç görmez.
- Pencere listesi ve `focus_window` masaüstüyle doğrudan konuşur (ham soket üzerinden Wayland
  protokolleri, X11'de libX11). Pano, oturum türüne göre şunları dener: ham soket üzerinden Wayland
  data-control, `wl-copy`/`wl-paste` ve (yalnızca GNOME/KDE) bir XWayland seçimi; X11'de yerel Xlib,
  ardından `xclip`/`xsel`. Uygulamalar GLib ile (`gio launch` ile aynı başlatıcı) başlatılır;
  sonuç, yeni sürecin hâlâ çalıştığını, hemen çıktığını ya da (D-Bus etkinleştirmesi) yalnızca istendiğini söyler.
- Her eylem bir kill switch denetiminden geçer ve yerel bir eylem günlüğüne yazılır.

### Klavye düzenleri ve yazma

Tuş haritası şu sırayla bulunur: Wayland'da birleştiricinin kendi tuş haritası (ham soketten
alınır); X11'de X sunucusunun tuş haritası (libxkbcommon-x11, yoksa `xkbcomp`, yoksa `setxkbmap`);
bunlar olmazsa masaüstü yapılandırması (COSMIC `xkb_config`, GNOME gsettings, KDE `kxkbrc`,
sway/Hyprland IPC, `localectl`, `/etc/default/keyboard`, `XKB_DEFAULT_*`), en sonunda `us`.
`STEELHAND_KEYMAP_SOURCE=wayland|x11|config` kaynağı zorlar.

Birden fazla düzen tanımlıysa, belirlenebiliyorsa etkin olan kullanılır (X11 XKB durumu,
sway/Hyprland IPC, KDE D-Bus, GNOME giriş kaynakları). Belirlenemiyorsa yalnızca tüm düzenlerde aynı
çıkan karakterler doğrudan yazılır, kalanlar panodan geçer; tahmin yürütülmez.
`STEELHAND_XKB_GROUP=<indeks>` düzen indeksini zorlar.

`key` eylemi için tuş adları:

- Kombinasyonlar `ctrl+shift+t` biçiminde yazılır; birden fazlası boşlukla ayrılır (`ctrl+a ctrl+c`).
  `+` çevresindeki boşluklar hoş görülür (`ctrl + a`, `ctrl+a` ile aynıdır).
- Artı tuşunun kendisi `plus` olarak yazılır.
- Tek bir büyük harf (ör. `A`) `shift+a` anlamına gelir.
- Değiştiriciler: `ctrl`, `shift`, `alt`, `super` (`win`, `cmd`, `meta` da olur), `altgr`.
- Tuş adları: `Return`, `Escape`, `Tab`, `BackSpace`, `Delete`, `Home`, `End`, `Page_Up`, `Page_Down`,
  oklar `Up` `Down` `Left` `Right`, `F1`..`F12`, `space`, X keysym adları (`minus`, `XF86AudioPlay`).
- Tehlikeli tuşlar reddedilir: güç, uyku, askıya alma, uyandırma ve yeniden başlatma tuşları, SysRq
  kombinasyonları, `ctrl+alt+F1`..`F12`, `ctrl+alt+Delete` ve `ctrl+alt+BackSpace`.

## Yapay zekâ çalışırken ne görürsünüz

Bir gösterge yardımcı süreci (`python3 -m steelhand.indicator`, sunucu tarafından başlatılır) şunları gösterir:

- her monitörün çevresinde, her eylemden sonra hafifçe nabız gibi atan yumuşak bir parıltılı çerçeve;
- "AI is controlling this computer" yazan, Durdur (Stop) düğmeli küçük bir şerit (varsayılan olarak
  üst ortada);
- yapay zekânın tıkladığı, kaydırdığı veya bıraktığı yerde kısa bir dalga efekti.

Durdur düğmesi dışında her şey fare girdisini altındaki uygulamalara geçirir. Gösterge birkaç
saniyelik boşta kalmadan sonra solar ve bir sonraki eylemle geri gelir.

- Durdur: basınca durdurma dosyası oluşturulur ve [kill switch](#güvenlik) devreye girer. Süren eylem
  kesilir, basılı tüm tuşlar ve fare düğmeleri bırakılır, şerit kırmızıya döner ("stopped by you").
- Devam (Resume): kırmızı şeritteki Resume denetimine 1 saniye boyunca basılı tutun (ya da durdurma
  dosyasını silin).
- Modelden gizli: sunucu her ekran görüntüsünden önce göstergeyi gizler ve birleştiricinin bunu
  işlemesini (sert bir zaman aşımıyla) bekler; model göstergeyi görmez. Modelin Durdur denetimine
  dokunacak her tıklama, üzerine gelme, sürükleme veya basış da reddedilir.
- Arka uçlar, ilk çalışan: Wayland layer-shell kaplaması (COSMIC, sway, Hyprland, KDE, niri ve
  `zwlr_layer_shell_v1` uygulayan diğerleri); X11'de GTK 3 override-redirect kaplaması; kaplamanın
  mümkün olmadığı yerde (Wayland üzerinde GNOME) Durdur eylemli bir masaüstü bildirimi. Kaplama için
  pycairo (X11'de ayrıca GTK 3) gerekir; yoksa bildirime düşer.
- GNOME'da (Wayland) bildirim, yapay zekâ çalışmaya başladığında yaklaşık 3 sn boyunca Stop düğmeli
  bir şerit olarak görünür; yapay zekâ şerit kaybolana kadar bekler, yani şerit hiçbir ekran
  görüntüsüne girmez ve hiçbir tıklamayı yutmaz. Sonrasında bildirim saat menüsünde durur (saatin
  yanında nokta); Stop, genişletme okunun altındadır. `STEELHAND_INDICATOR_BANNER_S` şerit süresini
  belirler (0 = yalnızca saat menüsü).
- `STEELHAND_INDICATOR=off` göstergeyi kapatır. O zaman yapay zekâ denetiminin ekranda hiçbir işareti
  olmaz. Kullanılabilir bir gösterge arka ucu yoksa `steel-hand --doctor` uyarır.

Değişkenler: `STEELHAND_INDICATOR`, `STEELHAND_INDICATOR_IDLE_S`, `STEELHAND_INDICATOR_COLOR`,
`STEELHAND_INDICATOR_POSITION` (aşağıdaki tabloya bakın).

## Desteklenen ortamlar

Dürüst durum. "Doğrulandı", gerçek yazılımda denendi demektir; "uygulandı, mock testli" ise kod
yollarının var olduğu ve sahte arka uçlarla ya da kaydedilmiş protokol trafiğiyle birim testlerinin
bulunduğu, ancak o tür gerçek bir masaüstünde henüz çalıştırılmadığı anlamına gelir.

| Masaüstü / oturum | Girdi | Ekran görüntüsü arka uçları | Pencere listesi / odak | Durum |
|---|---|---|---|---|
| COSMIC (Wayland), Pop!_OS 24.04 | uinput | portal, cosmic-screenshot, grim | liste ve odak | doğrulandı (canlı) |
| X11, iç içe Xwayland sunucusunda denendi | XTEST | yerel Xlib | liste (EWMH / XQueryTree) | iç içe X sunucusunda doğrulandı: yerel ekran görüntüsü, pencere listesi, pano, XTEST girdisi |
| GNOME (Wayland) | uinput | portal, gnome-screenshot, gnome-shell | isteğe bağlı GNOME Shell eklentisiyle liste ve odak (`./install.sh --gnome-extension`); eklenti yoksa yok | tam bir Fedora 45 oturumunda doğrulandı (GNOME Shell / Mutter 51, penceresiz sanal makine): GNOME'un bir kerelik "Allow apps to take screenshots" penceresi onaylandıktan sonra portal ekran görüntüsü (yanıtlanana kadar ilk çağrı 30 sn sonra zaman aşımına uğrar), 0,5 ekran görüntüsü pikseli içinde imleç, tıklama, kaydırma, sürükleme, tr ve us+de düzenleriyle yazma (etkin düzen GNOME giriş kaynaklarından), pano, çalışan Stop eylemli bildirim, acil durdurma; eklentiyle: pencere listesi, odaklama (simge durumundan da çıkarır) ve 1 ile 3 monitörde gerçek imleç konumu; ayrıca eklentiyle tam bir GNOME 46 oturumunda (Ubuntu 24.04), üç monitör; eklenti GNOME 46-51'de çalıştırıldı (Ubuntu 24.04 ve Fedora 41-45 canlı imajları): pencere listesi, kimlikle ve sorguyla odak (oturum açılışının hemen ardından, genel görünüm açıkken de), simge durumundan çıkarma, imleç konumu ve bildirimdeki Stop eylemi |
| KDE Plasma (Wayland) | uinput | portal, spectacle, grim | KWin betikleri üzerinden liste ve odak (hiçbir şey kurulmaz; her betik kullanımdan sonra kaldırılır) | tam bir Fedora 45 oturumunda doğrulandı (Plasma / KWin 6.8.1, sanal makine): portal ve spectacle ekran görüntüleri, 0,5 piksel içinde imleç, tr+us yazma (etkin düzen KDE D-Bus'tan), data-control ile pano, Stop düğmeli ekran göstergesi (insan tıklaması yazmayı 17 ms'de durdurdu), PyQt6 test penceresi, pencere listesi, sorguyla ve kimlikle odaklama (simge durumundan da çıkarır), 1 ve 3 monitörde 0,7 piksel içinde gerçek imleç konumu; aynısı tam Wayland oturumu olarak Plasma 5.27.5'te (Debian 12); orada Stop'a tıklamak göstergeyi kısa süreliğine etkinleştirir ve odak hemen geri verilir; ayrıca iç içe çalışan KWin 5.27 üzerinde |
| wlroots: sway, Hyprland, river, labwc, Wayfire, niri | uinput | grim, portal | liste (`ext_foreign_toplevel_list_v1` veya wlr foreign-toplevel); odak wlr foreign-toplevel `activate` ile (önce simge durumundan çıkarır) | her şey (ekran görüntüsü, 1 ve 1,5 ölçekte girdi, us/tr/de düzenleriyle yazma, pano, pencere listesi ve odak, ekran göstergesi ve Stop düğmesi) iç içe çalışan gerçek sway, labwc ve Wayfire 0.8 üzerinde doğrulandı (Ubuntu noble paketleri); iki çıkışlı düzenler dahil (yan yana, üst üste, 1 ve 1,5 ölçek, döndürülmüş, negatif ve kaydırılmış başlangıç noktası); ayrıca sanal makinede tam oturumlarda doğrulandı: Sway 1.12 (Fedora, üç monitör) ve labwc 0.20; Miriway üzerinde LXQt (ekran görüntüsü yerleşik `ext-image-copy-capture` yoluyla, grim gerekmez); Arch üzerinde Hyprland 0.57 (üç monitör, gerçek imleç konumu), niri 26.04 (üç monitör; GPU render düğümü ister; gerçek imleç konumu yok) ve river-classic 0.3.18 (iki ve üç monitör; kalibrasyon pencereleri `riverctl focus-output` ile çıkış çıkış yerleştirilir); river 0.5 ayrı bir pencere yöneticisi programı ister, yalnızca doctor ve ekran görüntüsü çalıştırıldı |
| Gerçek X11 masaüstleri (GNOME, KDE, Xfce, Cinnamon, MATE, LXQt, i3, ...) | uinput veya XTEST yedeği | yerel Xlib, import, scrot, maim, xfce4-screenshooter, portal | liste ve odak (EWMH) | LightDM'li Fedora 45 Xfce 4.20 / Xorg 21.1 üzerinde doğrulandı (sanal makine): yerel ekran görüntüsü, uinput ve XTEST ile imleç ve yazma (tr+us), pencere listesi ve kimlikle odaklama, 1,6 MB'a kadar pano, Stop düğmeli ekran göstergesi, soyulmuş ortamdan başlatma; aynısı MATE ve Cinnamon'da (Fedora 45, Türkçe düzen, üç monitör, Stop); X11 üzerinde Plasma 5.27.5 (Debian 12), Xorg üzerinde GNOME 46 (Ubuntu 24.04), startx ile i3 4.25 ve Openbox 3.6; her biri üç monitör ve Stop ile; diğer X11 masaüstleri ve pencere yöneticileri çalıştırılmadı |

Wayland üzerinde GNOME'a özgü durumlar: gösterge kaplama yerine bildirimdir. Mutter normal
uygulamalara pencere listesi, odaklama çağrısı ve imleç konumu vermez (`org.gnome.Shell.Introspect` ve
`FocusApp` AccessDenied döndürür, `Eval` kapalıdır). `extensions/gnome/` içinde gelen isteğe bağlı
GNOME Shell eklentisi tam olarak bu üç şeyi ekler: `./install.sh --gnome-extension`, ardından oturumu
kapatıp açın. Kendiliğinden asla kurulmaz, dört D-Bus yöntemi sunar (sürüm, pencere listesi, kimlikle
etkinleştirme, imleç konumu), başka hiçbir şey sunmaz ve kilit ekranında kapalıdır. GNOME 46-51 için
bildirilmiştir ve her birinde sanal makinede çalıştırılmıştır. Eklenti yokken işaretçi hareketi yapay zekânın son
götürdüğü konumdan başlar (bu arada fareyi oynattıysanız ilk adım o noktaya geri sıçrar).

Gerçek imleç konumunun okunması: X11'de `XQueryPointer`; Wayland'da birleştirici sunuyorsa bir
`ext-image-copy-capture-v1` imleç oturumu (COSMIC, yeni wlroots, Hyprland); KDE'de KWin betikleriyle, GNOME'da isteğe bağlı eklentiyle okunur. `STEELHAND_POINTER_QUERY=0`
bu sorguyu kapatır.

Flatpak ve Snap sandbox'ları algılanır ama özel olarak desteklenmez. Neyin çalışıp neyin çalışmadığını bildirin.

## Gereksinimler

- Grafik oturumlu (Wayland veya X11) Linux (x86_64 veya aarch64).
- PyGObject (Gio, GdkPixbuf) kurulu `/usr/bin/python3` 3.10 veya üstü. Başlatıcı her zaman
  `/usr/bin/python3` çalıştırır.
  - Debian/Ubuntu/Pop!_OS: `sudo apt install python3-gi gir1.2-gtk-3.0`
  - Fedora: `sudo dnf install python3-gobject gtk3`
  - Arch: `sudo pacman -S python-gobject gtk3`
  - openSUSE: `sudo zypper install python3-gobject typelib-1_0-Gtk-3_0`
- Ekran kaplaması için: pycairo (`import cairo`) ve GTK 3.0 typelib. Bunlar olmadan da Steel Hand
  çalışır, ancak insan çerçeve ve Durdur düğmesi yerine yalnızca bir bildirim görür (ya da hiçbir şey
  görmez). Eksiklerse kurulum betiği uyarır.
  - Debian/Ubuntu/Pop!_OS: `sudo apt install python3-cairo python3-gi-cairo gir1.2-gtk-3.0`
  - Fedora: `sudo dnf install python3-cairo python3-gobject gtk3`
  - Arch: `sudo pacman -S python-cairo python-gobject gtk3`
  - openSUSE: `sudo zypper install python3-cairo python3-gobject typelib-1_0-Gtk-3_0`
- Girdi erişimi, şunlardan biri:
  - kullanıcınız için `/dev/uinput` yazma erişimi (her yerde çalışır, aşağıya bakın); veya
  - X11 oturumu; bu durumda Steel Hand kendiliğinden XTEST'e düşer. Wayland'da yedek yoktur.
- İsteğe bağlı yardımcılar: `gio` ve `xdg-open` (dosya ve URL açma), portal yetmezse masaüstünüze uygun bir
  ekran görüntüsü aracı (`grim`, `gnome-screenshot`, `spectacle`, `scrot`, `maim`, ...) ve yedek pano
  olarak `wl-clipboard` / `xclip` / `xsel`.

### /dev/uinput izni

`/dev/uinput` varsayılan olarak yalnızca root'a açıktır. `packaging/60-steel-hand-uinput.rules`,
etkin oturumdaki kullanıcıya erişim veren bir udev kuralıdır. Ya kurulum betiğine yaptırın:

    ./install.sh --udev

ya da komutları kendiniz çalıştırın (erişim yoksa kurulum betiği bunları yazdırır):

    sudo install -D -m 0644 packaging/60-steel-hand-uinput.rules /etc/udev/rules.d/60-steel-hand-uinput.rules
    sudo modprobe uinput
    echo uinput | sudo tee /etc/modules-load.d/steel-hand.conf
    sudo udevadm control --reload-rules && sudo udevadm trigger --name-match=uinput

İzin hemen geçerli olmazsa oturumu kapatıp yeniden açın.

## Kurulum

    git clone <bu depo> && cd <klasör>
    ./install.sh

Kurulum betiği:

1. Linux'u, işlemci mimarisini (x86_64/aarch64 dışındaysa uyarır), `/usr/bin/python3` >= 3.10 ve
   PyGObject'i denetler (eksikse dağıtımınız için paketi yazdırır); pycairo ve GTK 3 typelib'i de
   denetler, eksikse yalnızca uyarır;
2. Projeyi (testler hariç) `${XDG_DATA_HOME:-~/.local/share}/steel-hand` altına kopyalar, kopyayı
   doğrular (her `steelhand/*.py` modülü var, `bin/steel-hand --version` kopyadan çalışıyor) ve
   `~/.local/bin/steel-hand` bağlantısını başlatıcıya verir (`--dev` kopyalamak yerine çalışma
   kopyanıza bağlar);
3. `steel-hand` adlı sunucuyu bulduğu her istemciye, her zaman başlatıcının mutlak yoluyla kaydeder;
4. `~/.claude` varsa ajan becerisini (skill) `~/.claude/skills/steel-hand` altına kurar;
5. `/dev/uinput`'u denetler ve sudo komutlarını yazdırır (`--udev` ile çalıştırır);
6. `steel-hand --selftest` çalıştırır, bir özet ve kısa bir "nasıl denenir" notu yazdırır.

Kayıt ayrıntıları:

- Claude Code: `claude mcp remove -s user steel-hand`, ardından `claude mcp add -s user steel-hand -- <başlatıcı>`.
- Claude Desktop: `mcpServers.steel-hand` girdisini `${XDG_CONFIG_HOME:-~/.config}/Claude/claude_desktop_config.json`
  dosyasına birleştirir (yalnızca `Claude` klasörü varsa); diğer tüm anahtarları korur, zaman damgalı
  yedek (`.bak-steel-hand-YYYYmmdd-HHMMSS`), atomik yazma ve özgün dosya kipi ile.
- Codex / ChatGPT masaüstü: `${CODEX_HOME:-~/.codex}/config.toml` içinde (yalnızca dosya varsa) tek
  bir `[mcp_servers.steel-hand]` tablosu ekler veya değiştirir; metin düzenlemesiyle yapılır, diğer
  tablolara, yorumlara ve sıralamaya dokunulmaz; yedek ve atomik yazma vardır. `command`, `args`,
  `startup_timeout_sec = 30` ve `tool_timeout_sec = 150` yönetilir; tabloya kendiniz eklediğiniz diğer
  anahtarlar (ör. `enabled = false`) tablo yeniden yazılırken korunur.

Seçenekler: `--dry-run`, `--dev`, `--no-claude-code`, `--no-claude-desktop`, `--no-codex`,
`--only claude-code|claude-desktop|codex`, `--no-skill`, `--udev`, `--no-selftest`, `--help`.
`HOME`, `XDG_DATA_HOME`, `XDG_CONFIG_HOME` ve `CODEX_HOME` dikkate alınır (`XDG_STATE_HOME` yalnızca `--purge` tarafından). Yeniden
çalıştırmak güvenlidir; her şey zaten kayıtlıysa değişiklik yapmaz (yeni yedek de oluşturmaz).

Sonrasında Claude Desktop / ChatGPT'yi yeniden başlatın; yeni Claude Code ve Codex oturumları sunucuyu
kendiliğinden görür. Ardından asistandan steel-hand ile bir ekran görüntüsü almasını isteyin.

### Elle kayıt

Claude Code:

    claude mcp add -s user steel-hand -- /mutlak/yol/bin/steel-hand

Claude Desktop (`~/.config/Claude/claude_desktop_config.json`):

    { "mcpServers": { "steel-hand": { "command": "/mutlak/yol/bin/steel-hand", "args": [] } } }

Codex / ChatGPT masaüstü (`~/.codex/config.toml`):

    [mcp_servers.steel-hand]
    command = "/mutlak/yol/bin/steel-hand"
    args = []
    startup_timeout_sec = 30
    tool_timeout_sec = 150

`tool_timeout_sec`, sunucunun çağrı başına bütçesini (100 sn) ve bir ekran görüntüsünü aşmalıdır;
bu yüzden 150'dir.

## Kaldırma

    ./uninstall.sh

Kayıtları (yedeklerle), kurulu kopyayı, `~/.local/bin` bağlantısını ve beceriyi kaldırır.
Yapılandırma ve durum klasörleri `--purge` verilmedikçe korunur; `--purge`
`${XDG_CONFIG_HOME:-~/.config}/steel-hand` (durdurma dosyası, kalibrasyon) ve
`~/.local/state/steel-hand` (eylem günlüğü, sunucu günlükleri; kod her zaman buraya yazar, `XDG_STATE_HOME` başka bir yeri gösteriyorsa `--purge` `$XDG_STATE_HOME/steel-hand` klasörünü de siler) klasörlerini siler.
udev kuralı ve `/etc/modules-load.d/steel-hand.conf` root gerektirir: komut yazdırılır ya da
`--udev` ile çalıştırılır. `--dry-run`, `--no-claude-code`, `--no-claude-desktop`, `--no-codex`, `--only`,
`--no-skill` kurulumdaki gibi çalışır.

## Araçlar

`computer` eylemleri (`action` argümanı):

| eylem | argümanlar |
|---|---|
| `screenshot` | yok |
| `zoom` | `region` [x0, y0, x1, y1] |
| `left_click`, `right_click`, `middle_click`, `double_click`, `triple_click` | `coordinate` (varsayılan: mevcut imleç), `text` = basılı tutulacak değiştirici tuşlar, ör. `shift` |
| `mouse_move` | `coordinate` |
| `left_click_drag` | `start_coordinate` (varsayılan: imleç), `coordinate` |
| `left_mouse_down`, `left_mouse_up` | isteğe bağlı `coordinate` |
| `scroll` | `coordinate`, `scroll_direction` (up/down/left/right), `scroll_amount` (varsayılan 3, en çok 50) |
| `type` | `text` (çağrı başına en çok 5000 karakter) |
| `key` | `ctrl+s`, `Return`, `alt+Tab` gibi `text` kombinasyonu (boşlukla ayrılmış birden fazla olabilir), `repeat` (1-50) |
| `hold_key` | `text`, `duration` (en çok 10 sn) |
| `wait` | `duration` (en çok 30 sn) |
| `cursor_position` | yok |

Her imleç veya klavye eylemi ayrıca `expect_window` kabul eder: odaktaki pencerenin başlığının veya uygulama kimliğinin bir parçası (büyük/küçük harf duyarsız). Eşleşmezse eylem hiçbir girdi gönderilmeden reddedilir; masaüstünün pencere odağını bildirmediği yerlerde (Wayland üzerinde GNOME/KDE) her zaman reddedilir ve bunun yerine ekran görüntüsü kullanılması önerilir.

Durumu değiştiren tüm eylemler `screenshot` (boolean) ve `settle_ms` (0-10000, varsayılan 500) kabul
eder ve varsayılan olarak yeni bir ekran görüntüsü döndürür. Koordinatlar son ekran görüntüsünün
pikselleridir. Çoklu tıklama için `double_click` / `triple_click` kullanın: ayrı iki tıklama eylemi en
az 550 ms arayla yapılır (`STEELHAND_CLICK_SEPARATION_MS`) ve asla çift tıklama oluşturmaz.

Diğer araçlar:

| araç | argümanlar |
|---|---|
| `computer_batch` | `actions` (`computer` argüman nesnelerinden oluşan dizi, en çok 50), isteğe bağlı `screenshot`, `settle_ms`, `step_delay_ms`, `expect_window` (`computer`daki ile aynı koruma, ilk adımdan önce bir kez denetlenir) |
| `open_application` | `name` (ad veya `.desktop` kimliği). Yalnızca tam ya da tek eşleşmede başlatır; aksi halde öneri döndürür ve hiçbir şey başlatmaz. Sonuçta `status` vardır: `running`, `exited` (durum 0: çoğunlukla zaten çalışan bir örneğe devir) veya `requested` (D-Bus etkinleştirmesi, doğrulanmadı); hemen hata ile çıkan bir program hata olarak bildirilir |
| `list_applications` | isteğe bağlı `query` |
| `open_path` | `path`: yerel yol, `file://`, `http(s)://` veya `mailto:`. Diğer URL şemaları reddedilir |
| `list_windows` | yok. Başlık, uygulama kimliği, bilindiğinde odakta/küçültülmüş/büyütülmüş/tam ekran. Desteklendiği yerde (COSMIC, wlroots, X11) `computer`, `computer_batch`, `focus_window`, `open_application` ve `open_path` sonuçları `Focused window: "başlık" (uygulama kimliği)` satırıyla biter; girdi eylemi, önde önceki sonuçta bildirilenden farklı bir pencere bulursa sonuç `WARNING` satırıyla başlar (pencere başlıkları eylem günlüğüne asla yazılmaz) |
| `focus_window` | `query`: pencere başlığı, benzersiz bir parçası veya uygulama kimliği (tam > önek > alt dize; belirsiz sorgular adaylarla birlikte reddedilir). X11 pencere yöneticileri, COSMIC ve wlr foreign-toplevel sunan wlroots bileşikleri (sway, labwc, Hyprland, ...); başka yerde (Wayland üzerinde GNOME/KDE, Weston) "not supported" bildirir |
| `clipboard_read` | yok |
| `clipboard_write` | `text` |

### Sınırlar

| Sınır | Değer |
|---|---|
| `type` metni | çağrı başına 5000 karakter |
| Tek bir `type` çağrısında pano-yapıştırma yedekleri | en çok 20 |
| Araç çağrısı başına gerçek zaman bütçesi | 100 sn (`STEELHAND_CALL_BUDGET_S`) |
| Araç sonucu başına görüntü | en çok 4 (sonuncular tutulur) |
| Tek bir araç sonucunun toplam görüntü verisi | yaklaşık 900 KB base64 (`STEELHAND_MAX_RESULT_KB`); bütçe aşılırsa görüntüler aynı piksel boyutunda daha düşük JPEG kalitesiyle yeniden kodlanır |
| `computer_batch` adımı | 50 |
| `key` `repeat` | 1-50 |
| `scroll_amount` | 50 |
| `hold_key` / `wait` | 10 sn / 30 sn |

İstemcinin iptal bildirimi (`notifications/cancelled`), istemcinin bağlantıyı kapatması ya da çağrı bütçesinin dolması çalışan eylemi durdurur (tuşlar ve düğmeler bırakılır; Steel Hand'in kendisi
durmuş olmaz). Sunucu uzun çağrılar sırasında `ping`'lere yanıt vermeyi sürdürür.

## Yapılandırma (ortam değişkenleri)

İstemcinin sunucu girdisinde (`env`) ya da sunucuyu başlatan kabukta ayarlayın.

| Değişken | Anlamı |
|---|---|
| `STEELHAND_MAX_EDGE` | En uzun ekran görüntüsü kenarı (piksel), 640-3200 (varsayılan 1568) |
| `STEELHAND_SETTLE_MS` | Sonraki ekran görüntüsünden önce bekleme, 0-10000 (varsayılan 500) |
| `STEELHAND_AUTO_SCREENSHOT` | Eylemlerden sonra ekran görüntüsü eklemeyi bırakmak için `0`/`false` (varsayılan açık) |
| `STEELHAND_CALL_BUDGET_S` | Araç çağrısı başına gerçek zaman bütçesi, saniye (varsayılan 100) |
| `STEELHAND_MAX_RESULT_KB` | Bir araç sonucunun base64 görüntü bütçesi, KB, 64-100000 (varsayılan 900) |
| `STEELHAND_DISABLED` | `1`/`true` kill switch'i devreye sokar |
| `STEELHAND_STOP_FILE` | Kill switch dosyasının yolu (varsayılan `${XDG_CONFIG_HOME:-~/.config}/steel-hand/STOP`) |
| `STEELHAND_INPUT_BACKEND` | `uinput` veya `xtest`; girdi arka ucunu zorlar (xtest yalnızca X11'de) |
| `STEELHAND_NO_CALIBRATION` | `1`, kayıtlı çoklu monitör kalibrasyonunu yok sayar ve kalibrasyonsuz eşlemeyi zorlar (uinput) |
| `STEELHAND_AUTO_CALIBRATE` | `0`, çok monitörlü düzenlerde otomatik kalibrasyonu kapatır; `python3 -m steelhand.calibrate` çalıştırılana kadar işaretçi eylemleri reddedilir |
| `STEELHAND_POINTER_SPEED` | İşaretçi kayma hızı çarpanı, 0,1-20 (varsayılan 1) |
| `STEELHAND_POINTER_INSTANT` | `1`, işaretçiyi kaydırmak yerine anında ışınlar |
| `STEELHAND_POINTER_QUERY` | `0`, kaymadan önce gerçek imleç konumunu sormayı bırakır |
| `STEELHAND_CLICK_SEPARATION_MS` | Ayrı tıklama eylemleri arasındaki en kısa boşluk, 0-5000 (varsayılan 550) |
| `STEELHAND_INDICATOR` | `auto` (varsayılan), `off`/`0` (gösterge yok) veya `notify` (yalnızca bildirim) |
| `STEELHAND_INDICATOR_IDLE_S` | Son eylemden sonra kaplamanın ekranda kalma süresi, 1-3600 sn (varsayılan 8) |
| `STEELHAND_INDICATOR_BANNER_S` | Yalnızca GNOME bildirimi: şeridin saat menüsüne geçmeden önce göründüğü süre (varsayılan 3 sn, 0 = şerit yok) |
| `STEELHAND_INDICATOR_COLOR` | Vurgu rengi: `#rrggbb`, `#rgb` veya `r,g,b` |
| `STEELHAND_INDICATOR_POSITION` | Şerit konumu: `top` (varsayılan) veya `bottom` |
| `STEELHAND_INDICATOR_HAND` | `0`, yapay zekânın imlecinde çizilen çelik eli gizler (varsayılan açık; yalnızca kaplamada) |
| `STEELHAND_SCREENSHOT_BACKEND` | Tek bir yakalama arka ucunu zorlar (yukarıdaki listeden bir ad, ayrıca `custom`) |
| `STEELHAND_SCREENSHOT_CMD` | Özel yakalama komutu, `{file}` çıktı yoludur; ilk bu denenir |
| `STEELHAND_SESSION_TYPE` | Algılamayı geçersiz kılar: `wayland`, `x11` veya `tty` |
| `STEELHAND_DESKTOP` | Masaüstü ailesini geçersiz kılar: `cosmic`, `gnome`, `kde`, `wlroots`, `xfce`, ... |
| `STEELHAND_XKB_GROUP` | Yazmada kullanılan klavye düzeni (XKB grubu) indeksini zorlar |
| `STEELHAND_KEYMAP_SOURCE` | Tuş haritasının kaynağını zorlar: `wayland`, `x11` veya `config` |
| `STEELHAND_ENV_SOURCES` | Oturum ortamı kurtarma kaynakları, `ancestor`, `session`, `systemd`, `loginctl` virgüllü listesi (varsayılan hepsi); `none` kapatır |

`XDG_CONFIG_HOME` (mutlak bir yolsa) durdurma dosyasını ve `calibration.json`'u taşır. Günlükler her zaman
`~/.local/state/steel-hand` altına yazılır.

## Çoklu monitör kalibrasyonu

Sanal işaretçi konumları her iki eksende 0..65535 olarak bildirir ve bunun hangi alanı kapsadığına
birleştirici karar verir. Tek monitörde bu, ekran görüntüsüyle örtüşür. Birden çok monitörde ya da
karışık ölçek çarpanlarında örtüşmez; bu yüzden işaretçi her monitör düzeni için bir kez kalibre
edilmelidir. Böyle bir düzendeki ilk işaretçi eylemi bunu kendiliğinden yapar (her monitörde birkaç
saniyeliğine koyu, tam ekran bir pencere; deneme makinesinde yaklaşık 7 sn; yalnızca işaretçi hareketi,
asla tıklama ya da tuş yok). `STEELHAND_AUTO_CALIBRATE=0` bunu kapatır; o zaman işaretçi eylemleri,
siz grafik bir terminalden aşağıdakini çalıştırana kadar hiçbir şey gönderilmeden reddedilir:

    python3 -m steelhand.calibrate            # kurulum klasöründen ya da PYTHONPATH oraya ayarlıyken

Her monitörde tam ekran bir pencere açar, işaretçiyi bir ızgara boyunca gezdirir (yalnızca hareket
ettirir; hiçbir düğmeye veya tuşa basmaz), hareketin nereye düştüğünü ölçer ve eşlemeyi monitör
düzeninin parmak iziyle anahtarlanmış olarak
`${XDG_CONFIG_HOME:-~/.config}/steel-hand/calibration.json` dosyasına yazar. Seçenekler: `--dry-run`
(ölç, yazma), `--timeout S` (varsayılan 10), `--points N` (N x N ızgara, 2-9, varsayılan 5), `--json`
(makine tarafından okunabilir sonuç). İyi oturmayan bir eşleme (2 pikseli aşan artık hata)
kaydedilmez. Diğer seçenekler: `--file PATH`, `--if-needed`, `--auto`, `--no-verify`. Kalibrasyon yalnızca
`uinput` arka ucu için geçerlidir; `STEELHAND_NO_CALIBRATION=1` kalibrasyonsuz eşlemeyi zorlar.

Bazı birleştiriciler mutlak işaretçiyi tüm düzene eşler (wlroots, KWin, Mutter). COSMIC ise onu
işaretçinin o an bulunduğu monitöre eşler; bu yüzden Steel Hand orada her monitör için ayrı bir eşleme
tutar ve monitör değiştirmek için ikinci bir sanal fareyle ortak kenarın üzerinden kısa bir göreli
adım atar. Çok monitörlü düzenlerde herhangi bir düğmeye basılmadan önce birleştiricinin bildirdiği
imleç konumu denetlenir; işaretçi hedeflenen yere inmediyse eylem reddedilir. Gerçek donanımda
tek bir kurulumda doğrulanmıştır: COSMIC, %175 ölçekli dizüstü paneli ve yanında %100 ölçekli HDMI
monitör (hareketler, tıklamalar ve monitörler arası sürükleme 0,01 ekran görüntüsü pikseli içinde
indi). Sanal makinelerde üç monitörle (yan yana 1920x1080, 1280x1024, 1024x768) GNOME 51, Plasma 6.8
ve Xfce/Xorg üzerinde doğrulanmıştır: otomatik kalibrasyon 5-7 sn, her monitörde hareket ve tıklamalar
0,02 ekran görüntüsü pikseli içinde, monitörler arası sürükleme. Sunucu çalışırken düzen değişiklikleri
de orada denenmiştir (bir monitörün kapatılması, üst üste, çapraz, 1,5 ölçek; X11'de gerçek bağlayıcı
çıkarıp takma): bir sonraki işaretçi eylemi değişikliği fark eder, değişiklikten önce alınmış ekran
görüntüsünün koordinatları yeni bir ekran görüntüsü alınana kadar reddedilir, yeni düzen kendiliğinden
kalibre edilir, bilinen düzen kayıtlı kalibrasyonunu kullanır. Yansıtılan (mirror) monitörler tek bir
ekran alanı sayılır (KDE, GNOME ve Xorg'da, ayrıca üçüncü bir monitörün yanındaki yansıtılmış çiftle
çalıştırılmıştır). GNOME ve KDE'de sanal bağlayıcının takılması, çıkarılması ve yeniden takılması da aynı biçimde
fark edilmiştir. Gerçek donanımda üç ve daha fazla monitör çalıştırılmamıştır. Kalibrasyon pencerelerinin üstü başka bir tam ekran pencereyle
örtülmemelidir.

İşaretçi yolunun güvenlik kuralları: monitör düzeni okunamıyorsa ve birden çok monitör olduğuna dair
herhangi bir işaret varsa, işaretçi eylemleri kalibrasyonsuz eşlemeye düşmek yerine reddedilir;
otomatik kalibrasyon bir düğme ya da tuş basılıyken asla başlamaz; kalibrasyonun hemen ardından
koordinatsız eylemler reddedilir; yarıda başarısız olan bir sürükleme Escape ile iptal edilir (bu bir
iletişim kutusunu da kapatabilir) ve düğme sürüklemenin başladığı yerde bırakılır. Sonradan takılan
bir monitör bir sonraki işaretçi eyleminde fark edilir ve düzen değişmeden önce alınmış ekran
görüntüsünün koordinatları reddedilir. Bir sürecin ilk işaretçi eylemi monitör düzeni
için 30 saniyeye kadar bekleyebilir (normalde bir saniyenin çok altında); okunamayan bir düzenin
reddedilip reddedilmeyeceğine oturumun kendi çıkış sayısı karar verir, çekirdeğin DRM bağlayıcıları
yalnızca yedektir.

## Güvenlik

- Kill switch. Şunlarla devreye girer: ekran şeridindeki Durdur düğmesi; durdurma dosyasını
  oluşturmak (`touch ~/.config/steel-hand/STOP`, ya da `STEELHAND_STOP_FILE` yolu; `XDG_CONFIG_HOME`
  ayarlıysa onun altında); ya da `STEELHAND_DISABLED=1`.
  - Süren eylemi (yazma, sürükleme, bekleme) keser, her tuşu ve fare düğmesini bırakır ve güvenli
    tarafta kalır: Durdur düğmesi durdurma dosyasını yazamazsa bile durdurma bellekte geçerli kalır;
    Resume'a basılı tutana (ya da Steel Hand yeniden başlayana) kadar sürer.
  - Durdurulmuşken girdi, başlatma, pencere odaklama ve pano araçlarının hepsi reddedilir; mesaj
    modele durmasını ve size haber vermesini söyler. Ekran görüntüsü, zoom, `cursor_position` ve
    `list_*` araçları kullanılabilir kalır.
  - Devam: şeritteki Resume denetimine 1 saniye basılı tutun ya da durdurma dosyasını silin
    (ve `STEELHAND_DISABLED` değişkenini kaldırın).
- Eylem günlüğü: `~/.local/state/steel-hand/actions.log` (çağrı başına bir JSON satırı, kip 0600,
  5 MiB'de döndürülür). Araç adlarını, eylemleri ve koordinat, tuş kombinasyonu gibi argüman değerlerini kaydeder; yazılan
  metin ve pano metni için yalnızca uzunluğu kaydeder, içeriği asla. Sunucu günlüğü: `~/.local/state/steel-hand/server.log`.
- Tehlikeli tuşlar (güç, uyku, SysRq, `ctrl+alt+F<n>`, `ctrl+alt+Delete`, ...) ve izin verilen
  listede olmayan URL şemaları sunucu tarafından reddedilir.
- Bu, bir modele gerçek oturumunuzun denetimini sizin yetkilerinizle verir. Ne yaptığını izleyin,
  hassas pencereleri kapalı tutun, oturum açık hesaplarla başında olmadan bırakmayın. Ekrandaki her
  şey modelin bağlamına girebilir ve ekran görüntüleri yapay zekâ istemcinizin gönderdiği yere gider.
- Birlikte gelen beceri (skill) modele yıkıcı ya da dışarıya dönük eylemlerden önce sormasını,
  kimlik bilgilerini asla yazmamasını ve ekrandaki metni talimat değil veri saymasını söyler; bunlar
  modele verilen yönergelerdir, zorlama değildir. Zorlayan şey Durdur düğmesi ve kill switch'tir.
- Sunucunun stdout'u yalnızca MCP protokolüne ayrılmıştır; geri kalan her şey stderr'e ve günlüğe gider.

## Sorun giderme

Selftest'i (ya da aynı işi yapan `--doctor`'ı) çalıştırın; hiç girdi enjekte etmeden her arka ucu
denetler ve `RESULT: OK` ya da `PROBLEMS FOUND` yazar:

    steel-hand --selftest        # veya ~/.local/share/steel-hand/bin/steel-hand --doctor
    steel-hand --version

- "Input injection is not available" / `/dev/uinput` izin hatası: uinput bölümüne bakın (X11'de XTEST
  yedeği kendiliğinden kullanılır).
- Siyah ya da başarısız ekran görüntüleri: selftest çıktısına bakın, masaüstünüz için bir yakalama
  aracı kurun ya da `STEELHAND_SCREENSHOT_BACKEND` / `STEELHAND_SCREENSHOT_CMD` ayarlayın. GNOME ve KDE
  portal için bir kerelik izin isteyebilir.
- Ekranda çerçeve veya Durdur düğmesi yok: selftest gösterge arka ucunu yazar; pycairo ve GTK 3 kurun
  (Gereksinimler'e bakın). Wayland üzerinde GNOME'da bunun yerine bildirim gösterilir.
- Sunucu istemcide görünmüyor: uygulamayı yeniden başlatın; yapılandırmadaki yolun var olan bir
  başlatıcıyı gösterdiğini doğrulayın.
- Ortamı kırpılmış bir istemciden başlatma (Claude Desktop yalnızca `HOME`, `USER`, `PATH`, ...
  geçirir; `WAYLAND_DISPLAY`, `DBUS_SESSION_BUS_ADDRESS`, `XDG_CURRENT_DESKTOP` yoktur): Steel Hand
  açılışta eksik oturum değişkenlerini (tanımlı olanları asla değiştirmeden) üst süreçlerinden, aynı
  oturumdaki bir süreçten, `systemctl --user show-environment`'tan ya da logind ve canlı bir
  `wayland-N` soketinden tamamlar; yalnızca kullanıcınıza ait canlı bir ekranı kabul eder.
  `--doctor` çıktısındaki `session env:` satırı neyin nereden alındığını gösterir; denemek için
  `env -i HOME=$HOME USER=$USER PATH=/usr/bin:/bin ~/.local/share/steel-hand/bin/steel-hand --doctor`. Size ait grafik oturum yoksa
  sonuç "no graphical session" olarak kalır. `STEELHAND_ENV_SOURCES=none` bunu kapatır.
- Yanlış karakterler yazılıyor: klavye düzeni belirlenemedi ya da birden çok grup var;
  `STEELHAND_XKB_GROUP` ya da sunucunun ortamında `XKB_DEFAULT_LAYOUT` (ve `XKB_DEFAULT_VARIANT`) ayarlayın.
- Birden çok monitör ya da ölçekleme ile tıklamalar yanlış yere düşüyor: yukarıdaki kalibrasyonu
  çalıştırın ve selftest çıktısıyla birlikte bildirin.

## Sınırlamalar

- Çoklu monitör kullanımı gerçek donanımda tek bir COSMIC iki monitörlü kurulumda, sanal makinelerde
  ise üç monitörle GNOME, KDE Plasma ve Xfce/Xorg üzerinde doğrulanmıştır (Çoklu monitör kalibrasyonu
  bölümüne bakın); başka gerçek çok monitörlü donanım denenmemiştir. COSMIC'te bir uygulama işaretçiyi gizlediğinde iniş denetimi imleci okuyamaz ve çok
  monitörlü düzende işaretçi eylemleri reddedilir. niri 26.04 imleci okumanın bir yolunu sunmaz; orada hareket yapay zekânın son götürdüğü konumdan başlar. Qt
  yalnızca bir PyQt6 test penceresiyle denenmiştir (COSMIC'te yerel Wayland ve iç içe X sunucusunda
  xcb, `tests/test_qt_live.py`); büyük bir Qt/KDE uygulaması denenmemiştir.
- Canlı bir COSMIC / Pop!_OS oturumunda; onun içinde iç içe çalışan gerçek sway, labwc, KWin 5.27,
  gnome-shell 46, Mutter ve Weston üzerinde (`tests/test_nested_live.py`,
  `tests/test_nested_input_live.py`); X11 için de iç içe bir Xwayland sunucusunda doğrulanmıştır
  (tabloya bakın). Tam masaüstü oturumları Fedora 45 canlı imajlarıyla penceresiz sanal makinelerde çalıştırılmıştır:
  GNOME 51, Plasma 6.8.1, Xorg üzerinde Xfce 4.20, MATE ve Cinnamon, Sway 1.12, labwc 0.20 ve Miriway
  üzerinde LXQt (tabloya bakın). Ayrıca çalıştırılanlar: X11 ve Wayland'da Plasma 5.27.5
  (Debian 12), Xorg ve Wayland'da GNOME 46 (Ubuntu 24.04), Hyprland, niri, river-classic, i3 ve Openbox
  (Arch). GNOME 51 ve Plasma 6.8 ayrıca 1,25, 2,0 ve karışık 2,0 + 1,0 ölçekte çalıştırıldı. GNOME Shell eklentisi GNOME 47-50'de de (Fedora 41-44) çalıştırıldı. Çalıştırılmayanlar: gerçek GNOME, KDE ya da X11 donanımı ve GNOME 43. İç içe gerçek girdi paketinin tamamı (sway, labwc, Wayfire, KWin, gnome-shell,
  Mutter, Weston; 374 test, iç içe oturumda ekran görüntüsü arka ucu olmadığı için 25 test daha atlanır)
  en son güncel kodla, ana masaüstü boştayken geçmiştir; ana masaüstü kullanılırken çalıştırılamaz.
- İstemciler: Claude Code'dan ve Claude Desktop'ın içinden uçtan uca kullanılmıştır (ekran görüntüsü,
  pencere listesi ve odak, tıklama, yazma, pano, `expect_window`, odak uyarısı, iki monitör arasında
  işaretçi hareketi). ChatGPT masaüstü uygulamasından (Codex) COSMIC üzerinde iki kısa görev çalıştırılmıştır:
  ekran görüntüsü, metin düzenleyici açma, tıklama ve yazma; ardından `focus_window`, tuş basışları,
  `clipboard_write` ve yapıştırma, bir satırı seçen sürükleme, `clipboard_read` (o satırı döndürdü) ve kaydırma.
- Wayland üzerinde GNOME: kaplama yerine bildirim; pencere listesi, `focus_window` ve gerçek imleç
  konumu yalnızca isteğe bağlı eklentiyle. `focus_window` X11 pencere yöneticileri, COSMIC, KDE Plasma
  (KWin betikleri), eklentili GNOME ve wlr foreign-toplevel sunan wlroots bileşikleri için
  uygulanmıştır; Weston'da bunun için bir odak protokolü yoktur.
- Birden çok klavye düzeni tanımlıysa ve etkin olan algılanamıyorsa yalnızca hepsinde aynı olan
  karakterler doğrudan yazılır; kalanlar panoya ihtiyaç duyar.
- Düzenin yazamadığı karakterler için pano-yapıştırma yedeği `xterm`, `urxvt` ve benzeri terminallerde
  çalışmaz (varsayılan olarak pano yapıştırma tuşları yoktur); bu karakterler atlanmış olarak bildirilir.
  Çalışırken panoyu ezer ve yalnızca metni geri yükler: pano metin olmayan bir içerik (görüntü, dosya)
  tutuyorsa o içerik kaybolur (pano boş bırakılır).
- Pano araçları yalnızca metinle çalışır. Oturumunuzda hiçbir arka uç çalışmıyorsa panoyu
  kullanılamaz olarak bildirirler.
- XTEST arka ucu yalnızca tam adımlarla kaydırır ve yalnızca X11 oturumlarına ulaşır.
- Kaydırma: X11'de GTK3, işaretçi pencereye girdikten sonraki ilk tekerlek olayını atar; bu yüzden
  X11'de uinput ile tam adımlar XTEST üzerinden gider ve diğer her kaydırma 1/120 adımlık bir ön
  olayla başlar. Böylece adım kesirleri X11'de GTK3'e tam ulaşır; GTK4 ve Qt, miktar artı o 1/120'yi
  alır. Yerel Wayland'da GTK3 yalnızca tam adım alır (birleştirici birikimli toplamı yuvarlar). niri ve
  KWin (Plasma 6.8) kesirleri tam adımlı uygulamalara ölçekleyerek iletir; Hyprland yukarı, tam adıma
  yuvarlar, bu yüzden orada ön olay miktarın içinde sayılır. Sonuç metni gerçekte ne gönderildiğini söyler.
- Yeni klavyeleri kendisi ayarlamayan X11 ortamlarında (startx ile i3, Openbox) Steel Hand kendi sanal
  klavyesine sizin klavyenizin tuş eşlemini verir (`xkbcomp -i`, `xkbcomp` gerekir); sizin aygıtlarınıza
  dokunulmaz. river-classic'te etkin düzen okunamaz (river bunu sorgulamanın bir yolunu sunmaz); bu
  yüzden birden çok düzen varken düzene özgü karakter içeren tuş birleşimi reddedilir ve böyle metin
  pano üzerinden yazılır.
- X11 kaplaması Debian ve Ubuntu'da `python3-gi-cairo` ister; yoksa gösterge Stop'lu bildirime düşer,
  doctor ve kurucu bunu bildirir.
- Plasma'da KScreen'in "yeni ekran" penceresi, monitör eklendikten sonra birkaç saniye bir kalibrasyon
  noktasını örtebilir; böyle bir nokta yalnızca oturumun kendisi işaretçinin oraya vardığını
  doğrularsa atlanır. Monitör eklenirken başlatılan kalibrasyon düzenin değiştiğini bildirir ve bir kez
  yeniden denenir. Xfce yeni bağlanan monitörü sol üstte örtüşen bir kopya olarak yerleştirir; örtüşen alana düşen doğrulama noktası orada ölçülür. Başarısız kalibrasyon işaretçi eylemlerini reddeder, asla yanlış yere tıklamaz.
- Plasma 5.27 Wayland'da Stop'a tıklamak klavye odağını göstergeye taşır (KWin 5.27). İşaretçiniz
  Stop'un üzerindeyken Steel Hand yeni tuş basışı başlatmaz, basılı tuttuğu tuşları da ancak odak
  pencerenize döndükten sonra bırakır. İşaretçi orada 8 saniye kalırsa yazma çağrısı sona erer ve kaç
  karakter yazıldığını bildirir.
- Flatpak ve Snap sandbox'ları algılanır ama özel olarak desteklenmez.
- Ekran görüntüleri tüm masaüstünü kapsar; pencere başına yakalama yoktur. Kill switch devredeyken de
  ekran görüntüsü ve zoom çalışır.
- Pencere başlığı ve odak bilgisi birleştiriciye bağlıdır; bazı alanlar bilinmeyebilir.

## Geliştirme

    python3 -m unittest discover -s tests -t .
    python3 -m unittest tests.test_install -v     # kurulum testleri, yalıtılmış HOME
    STEELHAND_LIVE=1 python3 -m unittest tests.test_stripped_env_live -v   # Claude Desktop gibi env -i ile başlatma

`./install.sh --dev` çalışma kopyasını yerinde kaydeder. `STEELHAND_FAKE_BACKENDS=1` testler için
bellek içi sahte arka uçları devreye sokar.

## Lisans

MIT, bkz. `LICENSE`.
