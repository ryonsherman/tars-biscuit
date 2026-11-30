package main

import (
	"encoding/binary"
	"fmt"
	"io"
	"os"
	"os/exec"
	"path/filepath"
	"strconv"
	"strings"
	"sync"
	"time"
)

const (
	ECH     = "/usr/local/bin/echod"
	APLAY   = "/usr/bin/aplay"
	AMX     = "/usr/bin/amixer"
	FRAME   = "/sys/bus/i2c/devices/0-003f/frame"
	DIR     = "/data/techo5-linux"
	PIPS    = DIR + "/pips"
	VOLF    = DIR + "/volume.state"
	LOG     = DIR + "/button-daemon.log"
	MUTED   = "/run/techo5/tars_muted"
	OVR     = "/run/techo5/led_override"
	LOCK    = "/run/techo5/tars_playing.lock"
	STOP    = "/run/techo5/tars_stop"
	WAKE    = "/run/techo5/force_wake"
	LISTEN  = "/run/techo5/tars_listening"
	ALERT   = "/run/techo5/has_alert"
	PLAY    = "/run/techo5/play_pcm"
	STANDBY = "/data/media/0/echo_dot_deploy/offline_pack/ack_standby.wav"

	CODE_VOLUP   = 115
	CODE_VOLDOWN = 114
	CODE_MUTE    = 113
	CODE_ACTION  = 138

	DEV_KEYS   = "keys"
	DEV_MTPKPD = "mtk-kpd"

	chunkMs   = 10
	chunkSize = 48000 / 1000 * chunkMs * 2 * 2 // 10ms, 48k stereo S16 = 1920 bytes
)

var (
	mu       sync.Mutex
	ledUntil time.Time

	streamMu  sync.Mutex
	streamCmd *exec.Cmd
	streamIn  io.WriteCloser
	streamGen int

	pipMu        sync.Mutex
	pipData      []byte
	replyPlaying bool

	rootPips map[string][]byte
)

// even 3 dB curve, -33dB (step1) .. 0dB (step12)
var volDB = []int{-33, -30, -27, -24, -21, -18, -15, -12, -9, -6, -3, 0}
var volPct = []int{0, 45, 53, 60, 66, 72, 77, 82, 87, 91, 96, 100} // fallback

var (
	keyMu   sync.Mutex
	lastKey = map[int]time.Time{}
)

func debounced(code int, d time.Duration) bool {
	keyMu.Lock()
	defer keyMu.Unlock()
	if t, ok := lastKey[code]; ok && time.Since(t) < d {
		return false
	}
	lastKey[code] = time.Now()
	return true
}

func logf(f string, a ...interface{}) {
	fh, _ := os.OpenFile(LOG, os.O_APPEND|os.O_CREATE|os.O_WRONLY, 0644)
	if fh == nil {
		return
	}
	fmt.Fprintf(fh, time.Now().Format("15:04:05")+" btn: "+f+"\n", a...)
	fh.Close()
}
func run(n string, a ...string) { exec.Command(n, a...).Run() }
func echod(a ...string)        { run(ECH, append([]string{"tools"}, a...)...) }
func exists(p string) bool     { _, e := os.Stat(p); return e == nil }

func writeFrame(s string)       { os.WriteFile(FRAME, []byte(s), 0644) }
func solid(r, g, b byte) string { return strings.Repeat(fmt.Sprintf("%02x%02x%02x", r, g, b), 12) }
func ledOff()                   { writeFrame(strings.Repeat("000000", 12)) }

// arc grows from index 0 upward as step rises (lit = seg < step)
func arcStr(step int) string {
	if step < 0 {
		step = 0
	}
	if step > 12 {
		step = 12
	}
	var b strings.Builder
	for seg := 0; seg < 12; seg++ {
		if seg < step {
			b.WriteString("ffffff")
		} else {
			b.WriteString("000000")
		}
	}
	return b.String()
}

func readVol() int {
	n := 9
	if b, e := os.ReadFile(VOLF); e == nil {
		if v, er := strconv.Atoi(strings.TrimSpace(string(b))); er == nil && v >= 1 && v <= 12 {
			n = v
		}
	}
	return n
}
func saveVol(n int) { os.WriteFile(VOLF, []byte(strconv.Itoa(n)), 0644) }
func clampStep(s int) int {
	if s < 1 {
		return 1
	}
	if s > 12 {
		return 12
	}
	return s
}

func restoreLED() {
	if exists(MUTED) {
		writeFrame(solid(0xcc, 0, 0))
		return
	}
	if exists(ALERT) {
		writeFrame(solid(0xff, 0x88, 0))
		return
	}
	ledOff()
}
func showArc(step int) {
	os.WriteFile(OVR, []byte("1"), 0644)
	writeFrame(arcStr(step))
	mu.Lock()
	ledUntil = time.Now().Add(1200 * time.Millisecond)
	mu.Unlock()
}
func ledRestorer() {
	for {
		time.Sleep(150 * time.Millisecond)
		mu.Lock()
		due := !ledUntil.IsZero() && time.Now().After(ledUntil)
		if due {
			ledUntil = time.Time{}
		}
		mu.Unlock()
		if due {
			if exists(WAKE) || exists(LISTEN) || exists(LOCK) {
				continue
			}
			os.Remove(OVR)
			restoreLED()
		}
	}
}

// ---- speaker route (echod dotPaths[OutputSpeaker]) ----
func applyRoute() {
	for _, kv := range [][2]string{
		{"HPL Output Mixer L_DAC Switch", "1"},
		{"HPR Output Mixer R_DAC Switch", "1"},
		{"Audio_DacMux_Setting", "Off"},
		{"Right Channel Only", "On"},
		{"HP Driver Gain Volume", "6"},
		{"Audio_Amp_L_Switch", "On"},
		{"Audio_Amp_R_Switch", "On"},
		{"Speaker_Amp_Switch", "On"},
		{"Ext_Speaker_Amp_Switch", "On"},
	} {
		run(AMX, "-c", "0", "cset", "name="+kv[0], kv[1])
	}
}
func routeKeeper() {
	for {
		time.Sleep(2 * time.Second)
		if exists(STOP) {
			continue
		}
		applyRoute()
		mu.Lock()
		idleLed := ledUntil.IsZero()
		mu.Unlock()
		if idleLed && exists(OVR) && !exists(LISTEN) && !exists(LOCK) && !exists(WAKE) {
			os.Remove(OVR)
			restoreLED()
		}
	}
}

// ---- resident PCM stream ----
func loadPips() {
	rootPips = map[string][]byte{}
	for _, n := range []string{"vol_pip", "mute_on", "mute_off", "wake_chime"} {
		if b, e := os.ReadFile(PIPS + "/" + n + ".raw"); e == nil {
			rootPips[n] = b
		}
	}
}
func startStream() {
	streamMu.Lock()
	if streamIn != nil {
		streamMu.Unlock()
		return
	}
	cmd := exec.Command(APLAY, "-q", "-t", "raw", "-f", "S16_LE", "-r", "48000", "-c", "2", "-B", "80000", "-A", "20000", "-D", "hw:0,23")
	in, e := cmd.StdinPipe()
	if e != nil {
		streamMu.Unlock()
		logf("stream pipe: %v", e)
		return
	}
	if e := cmd.Start(); e != nil {
		streamMu.Unlock()
		logf("stream start: %v", e)
		return
	}
	streamCmd = cmd
	streamIn = in
	streamGen++
	gen := streamGen
	streamMu.Unlock()
	logf("stream up gen=%d", gen)
	go feedLoop(gen)
}
func stopStream() {
	streamMu.Lock()
	if streamIn == nil {
		streamMu.Unlock()
		return
	}
	in := streamIn
	c := streamCmd
	streamIn = nil
	streamCmd = nil
	streamGen++
	streamMu.Unlock()
	in.Close()
	if c != nil {
		c.Wait()
	}
	logf("stream down")
}
func feedLoop(gen int) {
	sil := make([]byte, chunkSize)
	streamMu.Lock()
	if streamGen != gen || streamIn == nil {
		streamMu.Unlock()
		return
	}
	in := streamIn
	streamMu.Unlock()
	// prefill ~60ms so the TAS5760 buffer has jitter margin (no underrun pops)
	for i := 0; i < 6; i++ {
		if _, e := in.Write(sil); e != nil {
			return
		}
	}
	tk := time.NewTicker(chunkMs * time.Millisecond)
	defer tk.Stop()
	for range tk.C {
		streamMu.Lock()
		if streamGen != gen || streamIn == nil {
			streamMu.Unlock()
			return
		}
		in = streamIn
		streamMu.Unlock()
		buf := sil
		pipMu.Lock()
		if len(pipData) > 0 {
			tmp := make([]byte, chunkSize)
			n := chunkSize
			if n > len(pipData) {
				n = len(pipData)
			}
			copy(tmp, pipData[:n])
			pipData = pipData[n:]
			buf = tmp
		}
		pipMu.Unlock()
		if _, e := in.Write(buf); e != nil {
			return
		}
		pipMu.Lock()
		done := replyPlaying && len(pipData) == 0
		if done {
			replyPlaying = false
		}
		pipMu.Unlock()
		if done {
			os.Remove(PLAY)
		}
	}
}
func playPip(name string) {
	b := rootPips[name]
	if len(b) == 0 {
		return
	}
	pipMu.Lock()
	pipData = b
	pipMu.Unlock()
}

func speaking() bool {
	pipMu.Lock()
	defer pipMu.Unlock()
	return replyPlaying
}
func stopReply() {
	pipMu.Lock()
	pipData = nil
	replyPlaying = false
	pipMu.Unlock()
	os.Remove(PLAY)
}

// replyWatcher streams a raw 48k stereo S16 PCM file (path in PLAY) through the resident stream,
// pop-free; removes PLAY once drained so tars-loop knows the reply finished.
func replyWatcher() {
	for {
		time.Sleep(80 * time.Millisecond)
		if !exists(PLAY) {
			continue
		}
		pipMu.Lock()
		busy := replyPlaying
		pipMu.Unlock()
		if busy {
			continue
		}
		b, e := os.ReadFile(PLAY)
		if e != nil {
			time.Sleep(150 * time.Millisecond)
			continue
		}
		p := strings.TrimSpace(string(b))
		if p == "" {
			time.Sleep(150 * time.Millisecond)
			continue
		}
		data, e := os.ReadFile(p)
		if e != nil || len(data) == 0 {
			logf("reply: bad %q", p)
			os.Remove(PLAY)
			continue
		}
		pipMu.Lock()
		pipData = data
		replyPlaying = true
		pipMu.Unlock()
		logf("reply play %s (%d bytes)", p, len(data))
	}
}

// release hw:0,23 for echod voice (TARS speech / wake); re-open after
func handoffWatcher() {
	up := false
	for {
		hold := exists(LOCK) // only speech needs hw:0,23 exclusive; capture (WAKE) runs alongside the stream
		if hold {
			if up {
				stopStream()
				up = false
			}
			time.Sleep(120 * time.Millisecond)
		} else {
			if !up {
				time.Sleep(500 * time.Millisecond)
				startStream()
				up = true
			}
			time.Sleep(150 * time.Millisecond)
		}
	}
}

// ---- volume / buttons ----
func setVol(step int, pip bool) {
	db := volDB[step-1]
	if e := exec.Command(AMX, "-c", "0", "sset", "PCM", "--", fmt.Sprintf("%ddB", db)).Run(); e != nil {
		run(AMX, "-c", "0", "sset", "PCM", fmt.Sprintf("%d%%", volPct[step-1]))
	}
	showArc(step)
	if pip {
		playPip("vol_pip")
	}
	logf("vol step=%d db=%d pip=%v", step, db, pip)
}
func volStep(delta int) {
	mu.Lock()
	s := clampStep(readVol() + delta)
	saveVol(s)
	mu.Unlock()
	setVol(s, true) // pip even at min/max
}
func cancelLed() {
	mu.Lock()
	ledUntil = time.Time{}
	mu.Unlock()
	os.Remove(OVR)
}
func toggleMute() {
	if exists(MUTED) {
		os.Remove(MUTED)
		os.Remove(ALERT)
		cancelLed()
		ledOff()
		playPip("mute_off")
		logf("mute=off")
		return
	}
	os.Remove(WAKE)
	os.Remove(LISTEN)
	os.Remove(LOCK)
	stopReply()
	os.WriteFile(MUTED, []byte("1"), 0644)
	cancelLed()
	writeFrame(solid(0xcc, 0, 0))
	playPip("mute_on")
	logf("mute=on")
}

// Action is a 3-state toggle: muted = no-op; listening/speaking = cancel the turn;
// idle = start listening (cyan + wake chime + force_wake), with a 6s safety clear.
func doAction() {
	if exists(MUTED) {
		logf("action: muted, noop")
		return
	}
	if speaking() || exists(LOCK) {
		stopReply()
		os.Remove(LOCK)
		os.Remove(WAKE)
		os.Remove(LISTEN)
		playPip("mute_on")
		cancelLed()
		ledOff()
		logf("action: cancel speech")
		return
	}
	if exists(LISTEN) || exists(WAKE) {
		logf("action: already listening, ignore")
		return
	}
	os.WriteFile(LISTEN, []byte("1"), 0644)
	mu.Lock()
	ledUntil = time.Now().Add(12 * time.Second)
	mu.Unlock()
	os.WriteFile(OVR, []byte("1"), 0644)
	writeFrame(solid(0, 0xff, 0xff))
	playPip("wake_chime")
	time.Sleep(140 * time.Millisecond)
	os.WriteFile(WAKE, []byte("1"), 0644)
	logf("action=wake")
	go func() {
		time.Sleep(6 * time.Second)
		if exists(LISTEN) {
			os.Remove(LISTEN)
			logf("listen timeout: cleared")
		}
	}()
}

// ---- evdev (by name, auto re-detect) ----
func findDev(want string) string {
	paths, _ := filepath.Glob("/sys/class/input/event*/device/name")
	for _, p := range paths {
		b, err := os.ReadFile(p)
		if err != nil {
			continue
		}
		if strings.TrimSpace(string(b)) == want {
			parts := strings.Split(p, "/")
			for _, seg := range parts {
				if strings.HasPrefix(seg, "event") {
					return "/dev/input/" + seg
				}
			}
		}
	}
	return ""
}
func readDevByName(want string) {
	for {
		path := findDev(want)
		if path == "" {
			time.Sleep(1 * time.Second)
			continue
		}
		f, err := os.Open(path)
		if err != nil {
			time.Sleep(500 * time.Millisecond)
			continue
		}
		logf("watching %s = %s", want, path)
		buf := make([]byte, 16)
		for {
			if _, err := io.ReadFull(f, buf); err != nil {
				break
			}
			typ := binary.LittleEndian.Uint16(buf[8:10])
			code := int(binary.LittleEndian.Uint16(buf[10:12]))
			val := int32(binary.LittleEndian.Uint32(buf[12:16]))
			if typ != 1 {
				continue
			}
			if val == 1 && (code == CODE_VOLUP || code == CODE_VOLDOWN || code == CODE_MUTE || code == CODE_ACTION) {
				logf("KEY %s code=%d val=%d", want, code, val)
			}
			if val != 1 && val != 2 {
				continue
			}
			switch code {
			case CODE_VOLUP:
				volStep(+1)
			case CODE_VOLDOWN:
				volStep(-1)
			case CODE_MUTE:
				if val == 1 && debounced(CODE_MUTE, 350*time.Millisecond) {
					toggleMute()
				}
			case CODE_ACTION:
				if val == 1 && debounced(CODE_ACTION, 350*time.Millisecond) {
					doAction()
				}
			}
		}
		f.Close()
		time.Sleep(500 * time.Millisecond)
	}
}

func main() {
	logf("daemon v6 (resident stream) start vol=%d", readVol())
	loadPips()
	applyRoute()
	setVol(readVol(), false)
	if exists(MUTED) {
		writeFrame(solid(0xcc, 0, 0))
	}
	startStream()
	go ledRestorer()
	go routeKeeper()
	go handoffWatcher()
	go replyWatcher()
	go func() {
		for {
			time.Sleep(2 * time.Second)
			if exists(STOP) {
				logf("tars_stop; exit")
				stopStream()
				os.Exit(0)
			}
		}
	}()
	go readDevByName(DEV_MTPKPD)
	readDevByName(DEV_KEYS)
}
