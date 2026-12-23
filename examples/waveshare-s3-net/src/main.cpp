// SPDX-License-Identifier: MIT
// M5 networking qualification firmware for Waveshare ESP32-S3-LCD-1.47 (SKU 28317).
//
// Profiles (selected via -DM5_PROFILE):
//   1 (sta)   : Station mode, DHCP, DNS, NTP, guest->host TCP/UDP/HTTP/HTTPS (with
//               positive & negative cert checks), host->guest TCP/UDP servers,
//               disconnect/reconnect, and UART0-triggered SW reboot.
//   2 (apsta) : Concurrent SoftAP + virtual captive portal (DNS wildcard + HTTP 302)
//               alongside station uplink (--wifi + --wifi-sta).
//   3 (live)  : Separate live Internet qualification (DNS, SNTP, HTTP, HTTPS with
//               CA certificate provided over UART0 at runtime; no certs stored in Git).
//
// Note: This exercises simulated 802.11 MAC/NAT paths under esp32sim, not physical RF.

#include <Arduino.h>
#include <DNSServer.h>
#include <WebServer.h>
#include <WiFi.h>
#include <WiFiClientSecure.h>
#include <WiFiUdp.h>
#include <lwip/sockets.h>
#include <sys/time.h>
#include <time.h>

#ifndef M5_PROFILE
#define M5_PROFILE 1
#endif

static constexpr char STA_SSID[] = "m5-lab";
static constexpr char STA_PASS[] = "m5-lab-pass";
static constexpr char AP_SSID[] = "m5-ap";
static constexpr char AP_PASS[] = "m5-ap-pass";

// Tracked across UART0 config so no ports, hosts, or certificates are baked into source.
struct Config {
  bool ready = false;
  bool offline = false;
  uint16_t tcpPort = 0;
  uint16_t udpPort = 0;
  uint16_t httpPort = 0;
  uint16_t httpsPort = 0;
  uint16_t httpsBadHostPort = 0;
  uint64_t epoch = 0;
  String host = "127.0.0.1";
  String caPem;
  String badCaPem;
  String liveHost = "example.com";
};

static Config gCfg;
static String gLine;
static int gReadingPem = 0; // 0 = none, 1 = trusted CA, 2 = untrusted CA
static String gPemBuf;
static uint32_t gLastReason = 0;
static bool gGotDisconnect = false;
static bool gRanOnce = false;

static WiFiServer gTcpServer(8080);
static WiFiUDP gUdpServer;
static bool gServersStarted = false;

#if M5_PROFILE == 2
static DNSServer gDns;
static WebServer gPortal(80);
static bool gPortalStarted = false;
#endif

// Read one key=value token from a space-separated UART0 command line.
static String argVal(const String &line, const char *key) {
  String prefix = String(key) + "=";
  int pos = line.indexOf(prefix);
  if (pos < 0) return "";
  int start = pos + prefix.length();
  int end = line.indexOf(' ', start);
  return end < 0 ? line.substring(start) : line.substring(start, end);
}

static void onWiFiEvent(WiFiEvent_t event, WiFiEventInfo_t info) {
  if (event == ARDUINO_EVENT_WIFI_STA_DISCONNECTED) {
    gGotDisconnect = true;
    gLastReason = info.wifi_sta_disconnected.reason;
    Serial.printf("M5_EVT DISCONNECTED reason=%u\n", (unsigned)gLastReason);
  } else if (event == ARDUINO_EVENT_WIFI_STA_GOT_IP) {
    Serial.printf("M5_EVT GOT_IP ip=%s gw=%s dns=%s\n",
                  WiFi.localIP().toString().c_str(),
                  WiFi.gatewayIP().toString().c_str(),
                  WiFi.dnsIP().toString().c_str());
  } else if (event == ARDUINO_EVENT_WIFI_AP_STACONNECTED) {
    Serial.println("M5_EVT AP_STA_CONNECTED");
  } else if (event == ARDUINO_EVENT_WIFI_AP_STAIPASSIGNED) {
    Serial.printf("M5_EVT AP_STA_IP ip=%s\n",
                  IPAddress(info.wifi_ap_staipassigned.ip.addr).toString().c_str());
  }
}

static bool connectSta(uint32_t timeoutMs) {
  gGotDisconnect = false;
  WiFi.begin(STA_SSID, STA_PASS);
  uint32_t t0 = millis();
  while (WiFi.status() != WL_CONNECTED && (millis() - t0) < timeoutMs) {
    delay(25);
  }
  return WiFi.status() == WL_CONNECTED;
}

static bool readHttpResponse(Client &client, int &statusCode, String &body) {
  statusCode = 0;
  body = "";
  uint32_t t0 = millis();
  while (!client.available() && client.connected() && (millis() - t0) < 6000) {
    delay(10);
  }
  String raw;
  t0 = millis();
  while ((client.available() || client.connected()) && (millis() - t0) < 4000) {
    while (client.available()) {
      raw += (char)client.read();
      t0 = millis();
    }
    if (!client.connected()) break;
    delay(10);
  }
  int lineEnd = raw.indexOf("\r\n");
  if (lineEnd > 0) {
    int sp = raw.indexOf(' ');
    if (sp > 0 && sp < lineEnd) statusCode = raw.substring(sp + 1, lineEnd).toInt();
  }
  int sep = raw.indexOf("\r\n\r\n");
  body = sep >= 0 ? raw.substring(sep + 4) : "";
  body.trim();
  return statusCode > 0;
}

static void startHostfwdServers() {
  if (gServersStarted) return;
  gTcpServer.begin();
  gTcpServer.setNoDelay(true);
  gUdpServer.begin(3333);
  gServersStarted = true;
  Serial.println("M5_SERVERS UP tcp=8080 udp=3333");
}

static void serviceHostfwdServers() {
  if (!gServersStarted) return;
  WiFiClient c = gTcpServer.available();
  if (c) {
    uint32_t t0 = millis();
    while (!c.available() && c.connected() && (millis() - t0) < 1500) delay(5);
    String req;
    while (c.available()) {
      req += (char)c.read();
      if (req.length() >= 1024) break;
    }
    if (req.startsWith("GET /health")) {
      const char body[] = "m5-guest-http-ok\n";
      c.printf("HTTP/1.1 200 OK\r\nContent-Type: text/plain\r\nContent-Length: %u\r\nConnection: close\r\n\r\n%s",
               (unsigned)(sizeof(body) - 1), body);
    } else {
      c.print("ECHO:");
      c.print(req);
    }
    c.flush();
    c.stop();
  }

  int pkt = gUdpServer.parsePacket();
  if (pkt > 0) {
    uint8_t buf[1500];
    int n = gUdpServer.read(buf, sizeof(buf));
    if (n > 0) {
      gUdpServer.beginPacket(gUdpServer.remoteIP(), gUdpServer.remotePort());
      gUdpServer.write((const uint8_t *)"ECHO:", 5);
      gUdpServer.write(buf, n);
      gUdpServer.endPacket();
    }
  }
}

#if M5_PROFILE == 1
static void runStaChecks() {
  if (gCfg.offline) {
    IPAddress ip;
    bool dnsOk = WiFi.hostByName("qualify.local.test", ip) == 1;
    Serial.printf("M5_CHECK OFFLINE_DNS ok=%d ip=%s\n", dnsOk ? 1 : 0, ip.toString().c_str());

    configTime(0, 0, "pool.ntp.org");
    time_t now = 0;
    uint32_t t0 = millis();
    while (now < 1700000000 && (millis() - t0) < 5000) {
      delay(50);
      time(&now);
    }
    bool ntpOk = now >= 1767225600 && now < 1767225660;
    Serial.printf("M5_CHECK OFFLINE_NTP ok=%d epoch=%lld\n", ntpOk ? 1 : 0, (long long)now);

    WiFiClient tc;
    bool connected = tc.connect(gCfg.host.c_str(), gCfg.tcpPort ? gCfg.tcpPort : 9, 1500);
    if (connected) tc.stop();
    Serial.printf("M5_CHECK OFFLINE_TCP_REFUSED ok=%d\n", connected ? 0 : 1);
    Serial.println("M5_DONE PROFILE=offline");
    return;
  }

  // Guest -> host TCP echo.
  {
    WiFiClient tc;
    bool ok = false;
    String reply;
    if (tc.connect(gCfg.host.c_str(), gCfg.tcpPort, 3000)) {
      tc.print("m5-tcp-ping\n");
      uint32_t t0 = millis();
      while (!tc.available() && (millis() - t0) < 2000) delay(10);
      reply = tc.readStringUntil('\n');
      reply.trim();
      ok = (reply == "ECHO:m5-tcp-ping");
      tc.stop();
    }
    Serial.printf("M5_CHECK TCP_G2H ok=%d reply=%s\n", ok ? 1 : 0, reply.c_str());
  }

  // Guest -> host UDP echo + exact MTU (1472 B) & oversize (>1472 B) check.
  // Use a raw lwIP UDP socket for the 1472/1473 boundary: Arduino's WiFiUDP::write()
  // chunks at 1460 bytes internally, which splits a 1472-byte datagram into 1460 + 12.
  // The upstream NAT intentionally drops UDP payloads > 1472 bytes without fragmenting.
  {
    int fd = socket(AF_INET, SOCK_DGRAM, IPPROTO_UDP);
    bool okSmall = false;
    int mtuReply = 0;
    int overReply = 0;
    if (fd >= 0) {
      struct timeval tv = { .tv_sec = 0, .tv_usec = 400000 };
      setsockopt(fd, SOL_SOCKET, SO_RCVTIMEO, &tv, sizeof(tv));
      struct sockaddr_in dst = {};
      dst.sin_family = AF_INET;
      dst.sin_port = htons(gCfg.udpPort);
      inet_pton(AF_INET, gCfg.host.c_str(), &dst.sin_addr);

      const char *msg = "m5-udp-ping";
      sendto(fd, msg, strlen(msg), 0, (struct sockaddr *)&dst, sizeof(dst));
      char sbuf[128] = {};
      int sn = recvfrom(fd, sbuf, sizeof(sbuf) - 1, 0, nullptr, nullptr);
      okSmall = (sn > 0 && strcmp(sbuf, "ECHO:m5-udp-ping") == 0);

      // 1472-byte payload fits inside one 1500-byte IPv4/UDP packet (1500 - 20 - 8).
      // Server echoes payloads >= 1400 bytes verbatim so the reply also stays <= 1472.
      static uint8_t mtuBuf[1473];
      static uint8_t rxBuf[1600];
      memset(mtuBuf, 0x4d, sizeof(mtuBuf));
      sendto(fd, mtuBuf, 1472, 0, (struct sockaddr *)&dst, sizeof(dst));
      tv.tv_sec = 2;
      tv.tv_usec = 0;
      setsockopt(fd, SOL_SOCKET, SO_RCVTIMEO, &tv, sizeof(tv));
      mtuReply = recvfrom(fd, rxBuf, sizeof(rxBuf), 0, nullptr, nullptr);

      // 1473-byte payload triggers IPv4 fragmentation in ESP32-S3 lwIP before
      // reaching the emulated AP. VirtualNet::ipv4() drops fragmented IPv4 packets,
      // so this exercises guest fragmentation rather than Nat::udp_out()'s >1472 B check;
      // verify.py tests Nat's unfragmented oversize drop separately on host->guest UDP.
      sendto(fd, mtuBuf, 1473, 0, (struct sockaddr *)&dst, sizeof(dst));
      tv.tv_sec = 0;
      tv.tv_usec = 400000;
      setsockopt(fd, SOL_SOCKET, SO_RCVTIMEO, &tv, sizeof(tv));
      int n = recvfrom(fd, rxBuf, sizeof(rxBuf), 0, nullptr, nullptr);
      overReply = n > 0 ? n : 0;
      close(fd);
    }
    Serial.printf("M5_CHECK UDP_G2H ok=%d mtu_rx=%d over_rx=%d\n",
                  (okSmall && mtuReply == 1472 && overReply == 0) ? 1 : 0,
                  mtuReply, overReply);
  }

  // Guest -> host HTTP.
  {
    WiFiClient hc;
    int code = 0;
    String body;
    bool ok = false;
    if (hc.connect(gCfg.host.c_str(), gCfg.httpPort, 3000)) {
      hc.printf("GET /m5 HTTP/1.1\r\nHost: %s:%u\r\nConnection: close\r\n\r\n",
                gCfg.host.c_str(), gCfg.httpPort);
      ok = readHttpResponse(hc, code, body) && code == 200 && body == "m5-http-ok";
      hc.stop();
    }
    Serial.printf("M5_CHECK HTTP_G2H ok=%d code=%d body=%s\n", ok ? 1 : 0, code, body.c_str());
  }

  // Guest -> host HTTPS with trusted ephemeral CA (positive) and untrusted CA (negative).
  if (gCfg.httpsPort > 0 && gCfg.caPem.length() > 0) {
    WiFiClientSecure tls;
    tls.setCACert(gCfg.caPem.c_str());
    tls.setHandshakeTimeout(10);
    int code = 0;
    String body;
    bool posOk = false;
    if (tls.connect(gCfg.host.c_str(), gCfg.httpsPort, 6000)) {
      tls.printf("GET /secure HTTP/1.1\r\nHost: %s:%u\r\nConnection: close\r\n\r\n",
                 gCfg.host.c_str(), gCfg.httpsPort);
      posOk = readHttpResponse(tls, code, body) && code == 200 && body == "m5-https-ok";
      tls.stop();
    } else {
      char err[128] = {};
      tls.lastError(err, sizeof(err));
      body = err;
    }
    Serial.printf("M5_CHECK HTTPS_VALID_CA ok=%d code=%d body=%s\n",
                  posOk ? 1 : 0, code, body.c_str());

    if (gCfg.badCaPem.length() > 0) {
      WiFiClientSecure badTls;
      badTls.setCACert(gCfg.badCaPem.c_str());
      badTls.setHandshakeTimeout(10);
      bool connected = badTls.connect(gCfg.host.c_str(), gCfg.httpsPort, 6000);
      char err[128] = {};
      if (connected) {
        badTls.stop();
      } else {
        badTls.lastError(err, sizeof(err));
      }
      Serial.printf("M5_CHECK HTTPS_INVALID_CA_REJECTED ok=%d err=%s\n",
                    connected ? 0 : 1, err);
    }

    if (gCfg.httpsBadHostPort > 0) {
      // Uses the trusted CA against a leaf cert issued for wrong-host.invalid so
      // rejection proves hostname/SAN verification rather than CA chain failure.
      WiFiClientSecure badHostTls;
      badHostTls.setCACert(gCfg.caPem.c_str());
      badHostTls.setHandshakeTimeout(10);
      bool connected = badHostTls.connect(gCfg.host.c_str(), gCfg.httpsBadHostPort, 6000);
      char err[128] = {};
      if (connected) {
        badHostTls.stop();
      } else {
        badHostTls.lastError(err, sizeof(err));
      }
      Serial.printf("M5_CHECK HTTPS_HOSTNAME_MISMATCH_REJECTED ok=%d err=%s\n",
                    connected ? 0 : 1, err);
    }
  }

  // Deliberate disconnect and reconnect cycle.
  {
    gGotDisconnect = false;
    WiFi.disconnect(false, false);
    uint32_t t0 = millis();
    while (!gGotDisconnect && (millis() - t0) < 3000) delay(20);
    // Latch before connectSta(), which resets gGotDisconnect.
    bool sawDisconnect = gGotDisconnect;
    bool reconn = connectSta(8000);
    WiFiClient hc;
    int code = 0;
    String body;
    bool httpOk = false;
    if (reconn && hc.connect(gCfg.host.c_str(), gCfg.httpPort, 3000)) {
      hc.printf("GET /m5 HTTP/1.1\r\nHost: %s:%u\r\nConnection: close\r\n\r\n",
                gCfg.host.c_str(), gCfg.httpPort);
      httpOk = readHttpResponse(hc, code, body) && code == 200 && body == "m5-http-ok";
      hc.stop();
    }
    Serial.printf("M5_CHECK RECONNECT ok=%d disc=%d http=%d\n",
                  (sawDisconnect && reconn && httpOk) ? 1 : 0,
                  sawDisconnect ? 1 : 0, httpOk ? 1 : 0);
  }

  startHostfwdServers();
  Serial.println("M5_DONE PROFILE=sta");
}
#endif

#if M5_PROFILE == 2
static void startApAndPortal() {
  if (gPortalStarted) return;
#ifdef M5_STANDALONE_AP
  WiFi.mode(WIFI_AP);
#else
  WiFi.mode(WIFI_AP_STA);
#endif
  bool apOk = WiFi.softAP(AP_SSID, AP_PASS, 6);
  IPAddress apIp = WiFi.softAPIP();
  Serial.printf("M5_AP STARTED ok=%d ssid=%s ip=%s\n", apOk ? 1 : 0, AP_SSID, apIp.toString().c_str());

  // Wildcard DNS redirects all captive-portal probes (e.g. captive.apple.com) to the SoftAP.
  gDns.start(53, "*", apIp);
  gPortal.on("/generate_204", []() {
    gPortal.sendHeader("Location", "http://192.168.4.1/portal", true);
    gPortal.send(302, "text/plain", "");
  });
  gPortal.on("/portal", []() {
    gPortal.send(200, "text/html", "<html><body>m5-captive-portal-ok</body></html>\n");
  });
  gPortal.onNotFound([]() {
    gPortal.sendHeader("Location", "http://192.168.4.1/portal", true);
    gPortal.send(302, "text/plain", "");
  });
  gPortal.begin();
  gPortalStarted = true;
  Serial.println("M5_PORTAL UP dns=53 http=80");
}

static void runApStaChecks() {
  startApAndPortal();
#ifdef M5_STANDALONE_AP
  Serial.println("M5_DONE PROFILE=ap");
  return;
#else
  bool staOk = connectSta(8000);
  Serial.printf("M5_CHECK APSTA_UPLINK ok=%d ip=%s\n",
                staOk ? 1 : 0, WiFi.localIP().toString().c_str());
  if (staOk && gCfg.httpPort > 0) {
    WiFiClient hc;
    int code = 0;
    String body;
    bool ok = false;
    if (hc.connect(gCfg.host.c_str(), gCfg.httpPort, 3000)) {
      hc.printf("GET /m5 HTTP/1.1\r\nHost: %s:%u\r\nConnection: close\r\n\r\n",
                gCfg.host.c_str(), gCfg.httpPort);
      ok = readHttpResponse(hc, code, body) && code == 200 && body == "m5-http-ok";
      hc.stop();
    }
    Serial.printf("M5_CHECK APSTA_HTTP ok=%d code=%d\n", ok ? 1 : 0, code);
  }
  Serial.println("M5_DONE PROFILE=apsta");
#endif
}
#endif

#if M5_PROFILE == 3
static void runLiveChecks() {
  IPAddress ip;
  bool dnsOk = WiFi.hostByName(gCfg.liveHost.c_str(), ip) == 1;
  Serial.printf("M5_LIVE DNS ok=%d host=%s ip=%s\n",
                dnsOk ? 1 : 0, gCfg.liveHost.c_str(), ip.toString().c_str());

  configTime(0, 0, "pool.ntp.org");
  time_t now = 0;
  uint32_t t0 = millis();
  while (now < 1700000000 && (millis() - t0) < 6000) {
    delay(50);
    time(&now);
  }
  Serial.printf("M5_LIVE NTP ok=%d epoch=%lld\n", now >= 1700000000 ? 1 : 0, (long long)now);

  // Plain HTTP.
  {
    WiFiClient hc;
    int code = 0;
    String body;
    bool ok = false;
    if (hc.connect(gCfg.liveHost.c_str(), 80, 5000)) {
      hc.printf("GET / HTTP/1.1\r\nHost: %s\r\nConnection: close\r\n\r\n", gCfg.liveHost.c_str());
      ok = readHttpResponse(hc, code, body) && code >= 200 && code < 400;
      hc.stop();
    }
    Serial.printf("M5_LIVE HTTP ok=%d code=%d len=%u\n", ok ? 1 : 0, code, (unsigned)body.length());
  }

  // Real HTTPS with CA certificate provided over UART0 at runtime.
  if (gCfg.caPem.length() > 0) {
    WiFiClientSecure tls;
    tls.setCACert(gCfg.caPem.c_str());
    tls.setHandshakeTimeout(15);
    int code = 0;
    String body;
    bool ok = false;
    if (tls.connect(gCfg.liveHost.c_str(), 443, 8000)) {
      tls.printf("GET / HTTP/1.1\r\nHost: %s\r\nConnection: close\r\n\r\n", gCfg.liveHost.c_str());
      ok = readHttpResponse(tls, code, body) && code >= 200 && code < 400;
      tls.stop();
    } else {
      char err[128] = {};
      tls.lastError(err, sizeof(err));
      body = err;
    }
    Serial.printf("M5_LIVE HTTPS_CA ok=%d code=%d detail=%u\n",
                  ok ? 1 : 0, code, (unsigned)body.length());
  }
  Serial.println("M5_DONE PROFILE=live");
}
#endif

static void handleLine(const String &line) {
  if (gReadingPem != 0) {
    if (line == "CA_END" || line == "BADCA_END") {
      if (gReadingPem == 1) gCfg.caPem = gPemBuf;
      else gCfg.badCaPem = gPemBuf;
      Serial.printf("M5_PEM_LOADED slot=%d bytes=%u\n", gReadingPem, (unsigned)gPemBuf.length());
      gPemBuf = "";
      gReadingPem = 0;
      return;
    }
    gPemBuf += line;
    gPemBuf += '\n';
    return;
  }

  if (line == "CA_BEGIN") {
    gPemBuf = "";
    gReadingPem = 1;
  } else if (line == "BADCA_BEGIN") {
    gPemBuf = "";
    gReadingPem = 2;
  } else if (line.startsWith("CFG ")) {
    gCfg.offline = argVal(line, "offline") == "1";
    String h = argVal(line, "host");
    if (h.length() > 0) gCfg.host = h;
    String lh = argVal(line, "live");
    if (lh.length() > 0) gCfg.liveHost = lh;
    gCfg.tcpPort = (uint16_t)argVal(line, "tcp").toInt();
    gCfg.udpPort = (uint16_t)argVal(line, "udp").toInt();
    gCfg.httpPort = (uint16_t)argVal(line, "http").toInt();
    gCfg.httpsPort = (uint16_t)argVal(line, "https").toInt();
    gCfg.httpsBadHostPort = (uint16_t)argVal(line, "https_badhost").toInt();
    String ep = argVal(line, "epoch");
    if (ep.length() > 0) {
      // Seed wall clock for local X.509 notBefore/notAfter validation without external NTP.
      gCfg.epoch = strtoull(ep.c_str(), nullptr, 10);
      struct timeval tv = { .tv_sec = (time_t)gCfg.epoch, .tv_usec = 0 };
      settimeofday(&tv, nullptr);
    }
    gCfg.ready = true;
    Serial.printf("M5_CFG_OK offline=%d tcp=%u udp=%u http=%u https=%u\n",
                  gCfg.offline ? 1 : 0, gCfg.tcpPort, gCfg.udpPort, gCfg.httpPort, gCfg.httpsPort);
  } else if (line == "RUN") {
    gRanOnce = false;
    gCfg.ready = true;
  } else if (line == "HTTP_PING") {
    WiFiClient hc;
    int code = 0;
    String body;
    bool ok = false;
    if (WiFi.status() == WL_CONNECTED && hc.connect(gCfg.host.c_str(), gCfg.httpPort, 3000)) {
      hc.printf("GET /m5 HTTP/1.1\r\nHost: %s:%u\r\nConnection: close\r\n\r\n",
                gCfg.host.c_str(), gCfg.httpPort);
      ok = readHttpResponse(hc, code, body) && code == 200 && body == "m5-http-ok";
      hc.stop();
    }
    Serial.printf("M5_HTTP_PING ok=%d code=%d\n", ok ? 1 : 0, code);
  } else if (line == "REBOOT") {
    Serial.println("M5_REBOOTING");
    Serial.flush();
    delay(50);
    ESP.restart();
  }
}

void setup() {
  Serial.setRxBufferSize(4096);
  Serial.begin(115200);
  delay(100);
  WiFi.onEvent(onWiFiEvent);
  Serial.printf("M5_BOOT profile=%d rst=%d\n", M5_PROFILE, (int)esp_reset_reason());

#if M5_PROFILE == 2
  startApAndPortal();
#else
  WiFi.mode(WIFI_STA);
#endif
  Serial.println("M5_READY");
}

void loop() {
  while (Serial.available()) {
    char c = (char)Serial.read();
    if (c == '\r') continue;
    if (c == '\n') {
      handleLine(gLine);
      gLine = "";
    } else if (gLine.length() < 256) {
      gLine += c;
    }
  }

  if (gCfg.ready && !gRanOnce) {
    gRanOnce = true;
#if M5_PROFILE == 1
    bool staOk = connectSta(8000);
    Serial.printf("M5_CHECK STA_ASSOC ok=%d ip=%s reason=%u\n",
                  staOk ? 1 : 0, WiFi.localIP().toString().c_str(), (unsigned)gLastReason);
    if (staOk) runStaChecks();
    else Serial.println("M5_DONE PROFILE=sta_failed");
#elif M5_PROFILE == 2
    runApStaChecks();
#elif M5_PROFILE == 3
    bool staOk = connectSta(8000);
    Serial.printf("M5_LIVE STA_ASSOC ok=%d ip=%s\n", staOk ? 1 : 0, WiFi.localIP().toString().c_str());
    if (staOk) runLiveChecks();
    else Serial.println("M5_DONE PROFILE=live_failed");
#endif
  }

  serviceHostfwdServers();
#if M5_PROFILE == 2
  if (gPortalStarted) {
    gDns.processNextRequest();
    gPortal.handleClient();
  }
#endif
  delay(2);
}
