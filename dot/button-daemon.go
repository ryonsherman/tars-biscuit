package main

import (
	"encoding/binary"
	"fmt"
	"io"
	"os"
	"os/exec"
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
	ALERT   = "/run/techo5/has_alert"
	STANDBY = "/data/media/0/echo_dot_deploy/offline_pack/ack_standby.wav"

	CODE_VOLUP   = 115
	CODE_VOLDOWN = 114
	CODE_MUTE    = 113
	CODE_ACTION  = 138
)

// perceptual curve: step 1..12 -> PCM percent
var volTable = []int{0, 45, 53, 60, 66, 72, 77, 82, 87, 91, 96, 100}

var (
	mu       sync.Mutex
	ledUntil time.Time
)

func logf(f string, a ...interface{}) {
	fh, _ := os.OpenFile(LOG, os.O_APPEND|os.O_CREATE|os.O_WRONLY, 0644)
	if fh == nil {
		return
	}
	fmt.Fprintf(fh, time.Now().Format("15:04:05")+" btn: "+f+"\n", a...)
	fh.Close()
}
func run(n string, a ...string) { exec.Command(n, a...).Run() }
func echod(a ...string)       { run(ECH, append([]string{"tools"}, a...)...) }
func voice(w string)          { echod("voice", w) }
func aplay(w string)          { run(APLAY, "-q", "-D", "hw:0,23", w) }
func exists(p string) bool    { _, e := os.Stat(p); return e == nil }

func writeFrame(s string) { os.WriteFile(FRAME, []byte(s), 0644) }
func solid(r, g, b byte) string { return strings.Repeat(fmt.Sprintf("%02x%02x%02x", r, g, b), 12) }
func arcStr(step int) string {
	s := ""
	for i := 0; i < 12; i++ {
		if i < step {
			s += "ffffff"
		} else {
			s += "000000"
		}
	}
	return s
}
func ledOff() { writeFrame(strings.Repeat("000000", 12)) }

func readVol() int {
	b, _ := os.ReadFile(VOLF)
	n, e := strconv.Atoi(strings.TrimSpace(string(b)))
	if e != nil || n < 1 || n > 12 {
		n = 9
	}
	return n
}
func saveVol(n int) { os.WriteFile(VOLF, []byte(strconv.Itoa(n)), 0644) }
func pct(step int) int {
	if step < 1 {
		step = 1
	}
	if step > 12 {
		step = 12
	}
	return volTable[step-1]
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
func applyVol(step int) {
	run(AMX, "-c", "0", "sset", "PCM", fmt.Sprintf("%d%%", pct(step)))
	showArc(step)
	if !exists(LOCK) {
		go aplay(PIPS + "/vol_pip.wav")
	}
	logf("vol step=%d pct=%d", step, pct(step))
}
func volStep(delta int) {
	mu.Lock()
	s := readVol() + delta
	if s < 1 {
		s = 1
	}
	if s > 12 {
		s = 12
	}
	saveVol(s)
	mu.Unlock()
	applyVol(s)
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
			os.Remove(OVR)
			restoreLED()
		}
	}
}
func toggleMute() {
	if exists(MUTED) {
		os.Remove(MUTED)
		restoreLED()
		if !exists(LOCK) {
			go aplay(PIPS + "/mute_off.wav")
		}
		logf("mute=off")
	} else {
		os.WriteFile(MUTED, []byte("1"), 0644)
		writeFrame(solid(0xcc, 0, 0))
		if !exists(LOCK) {
			go aplay(PIPS + "/mute_on.wav")
		}
		logf("mute=on")
	}
}

var lastActRelease time.Time

func shortAction() {
	if exists(MUTED) {
		os.Remove(MUTED)
	}
	writeFrame(solid(0, 0xff, 0xff))
	os.WriteFile(WAKE, []byte("1"), 0644)
	if !exists(LOCK) {
		go aplay(PIPS + "/wake_chime.wav")
	}
	mu.Lock()
	ledUntil = time.Now().Add(1200 * time.Millisecond)
	mu.Unlock()
	logf("action=wake")
}
func cancelAction() { run("pkill", "-f", "echod tools voice"); ledOff(); logf("action=cancel") }
func longAction()   { go voice(STANDBY); logf("action=standby") }

func readDev(path string) {
	f, err := os.Open(path)
	if err != nil {
		logf("open %s: %v", path, err)
		return
	}
	defer f.Close()
	buf := make([]byte, 16)
	var pressAt time.Time
	var pressed bool
	for {
		if _, err := io.ReadFull(f, buf); err != nil {
			time.Sleep(300 * time.Millisecond)
			continue
		}
		typ := binary.LittleEndian.Uint16(buf[8:10])
		code := int(binary.LittleEndian.Uint16(buf[10:12]))
		val := int32(binary.LittleEndian.Uint32(buf[12:16]))
		if typ != 1 {
			continue
		}
		if val == 1 && (code == CODE_VOLUP || code == CODE_VOLDOWN || code == CODE_MUTE || code == CODE_ACTION) {
			logf("KEY dev=%s code=%d val=%d", path, code, val)
		}
		if val != 1 && val != 2 {
			if code == CODE_ACTION && val == 0 && pressed {
				pressed = false
				dur := time.Since(pressAt)
				isDouble := !lastActRelease.IsZero() && pressAt.Sub(lastActRelease) < 500*time.Millisecond
				lastActRelease = time.Now()
				switch {
				case dur >= 3*time.Second:
					longAction()
				case isDouble:
					cancelAction()
				default:
					shortAction()
				}
			}
			continue
		}
		switch code {
		case CODE_VOLUP:
			volStep(+1)
		case CODE_VOLDOWN:
			volStep(-1)
		case CODE_MUTE:
			if val == 1 {
				toggleMute()
			}
		case CODE_ACTION:
			if val == 1 {
				pressAt = time.Now()
				pressed = true
			}
		}
	}
}

func main() {
	logf("daemon v3 start vol=%d", readVol())
	applyVol(readVol())
	go ledRestorer()
	go func() {
		for {
			time.Sleep(2 * time.Second)
			if exists(STOP) {
				logf("tars_stop; exit")
				os.Exit(0)
			}
		}
	}()
	go readDev("/dev/input/event1")
	readDev("/dev/input/event2")
}
