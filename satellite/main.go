// TARS Echo Dot 2nd Gen satellite.
//
// Single static Linux/ARM binary. No Android framework, curl, Python, or CGO.
// Mic capture and playback use tinycap/tinyplay; LEDs write the IS31FL3236
// frame sysfs node. Everything else is Go's standard library.
package main

import (
	"bytes"
	"context"
	"encoding/binary"
	"encoding/json"
	"errors"
	"flag"
	"fmt"
	"io"
	"math"
	"mime/multipart"
	"net/http"
	"net/url"
	"os"
	"os/exec"
	"os/signal"
	"path/filepath"
	"strconv"
	"strings"
	"sync"
	"sync/atomic"
	"syscall"
	"time"
	"unsafe"
)

const (
	ledCount      = 12
	sampleRate    = 16000
	channels      = 1
	bitsPerSample = 16
	frameBytes    = sampleRate * 2 / 50 // 20 ms S16LE
	minSpeechMS   = 180
)

var errInterrupted = errors.New("capture interrupted")
var errMuted = errors.New("muted")

type config struct {
	Server       string
	CapDev       int
	PlayDev      int
	OfflineDir   string
	EventDir     string
	TmpDir       string
	Speaker      string
	WakeWord     string
	LEDDev       string
	LEDOrder     string
	TinyCap      string
	TinyPlay     string
	ThresholdDB  float64
	SilenceMS    int
	MaxRecordS   int
	PollS        int
	WakeTimeoutS int
	TestSeconds  int
	Continuous   bool
	NoLED        bool
	TestMic      bool
	ScanButtons  bool
	Verbose      bool
}

func envStr(key, def string) string {
	if value := strings.TrimSpace(os.Getenv(key)); value != "" {
		return value
	}
	return def
}

func envInt(key string, def int) int {
	value := strings.TrimSpace(os.Getenv(key))
	if value == "" {
		return def
	}
	parsed, err := strconv.Atoi(value)
	if err != nil {
		return def
	}
	return parsed
}

func envFloat(key string, def float64) float64 {
	value := strings.TrimSpace(os.Getenv(key))
	if value == "" {
		return def
	}
	parsed, err := strconv.ParseFloat(value, 64)
	if err != nil {
		return def
	}
	return parsed
}

func envBool(key string, def bool) bool {
	value := strings.ToLower(strings.TrimSpace(os.Getenv(key)))
	if value == "" {
		return def
	}
	return value == "1" || value == "true" || value == "yes" || value == "on"
}

func parseConfig() config {
	cfg := config{
		Server:       envStr("TARS_SERVER", "http://192.168.7.50:8000"),
		CapDev:       envInt("TARS_CAP_DEV", 1),
		PlayDev:      envInt("TARS_PLAY_DEV", 0),
		OfflineDir:   envStr("TARS_OFFLINE_DIR", "/sdcard/tars_offline"),
		EventDir:     envStr("TARS_EVENT_DIR", "/dev/input"),
		TmpDir:       envStr("TARS_TMP_DIR", "/data/local/tmp"),
		Speaker:      envStr("TARS_SPEAKER", "Admin"),
		WakeWord:     envStr("TARS_WAKE_WORD", "hey tars"),
		LEDDev:       envStr("TARS_LED_DEV", "/sys/devices/soc/11007000.i2c/i2c-0/0-003f/frame"),
		LEDOrder:     strings.ToLower(envStr("TARS_LED_ORDER", "rgb")),
		TinyCap:      envStr("TARS_TINYCAP", "tinycap"),
		TinyPlay:     envStr("TARS_TINYPLAY", "tinyplay"),
		ThresholdDB:  envFloat("TARS_VAD_DB", -38),
		SilenceMS:    envInt("TARS_SILENCE_MS", 1200),
		MaxRecordS:   envInt("TARS_MAX_RECORD_S", 10),
		PollS:        envInt("TARS_POLL_S", 3),
		WakeTimeoutS: envInt("TARS_WAKE_TIMEOUT_S", 5),
		TestSeconds:  envInt("TARS_TEST_SECONDS", 2),
		Continuous:   envBool("TARS_CONTINUOUS", false),
		NoLED:        envBool("TARS_NO_LED", false),
		Verbose:      envBool("TARS_VERBOSE", false),
	}

	flag.StringVar(&cfg.Server, "server", cfg.Server, "backend base URL")
	flag.IntVar(&cfg.CapDev, "cap-dev", cfg.CapDev, "tinycap device: 1=pcmC0D1c, 7=pcmC0D7c")
	flag.IntVar(&cfg.PlayDev, "play-dev", cfg.PlayDev, "tinyplay device")
	flag.StringVar(&cfg.OfflineDir, "offline-dir", cfg.OfflineDir, "directory containing offline_pack WAVs")
	flag.StringVar(&cfg.EventDir, "event-dir", cfg.EventDir, "evdev directory")
	flag.StringVar(&cfg.TmpDir, "tmp-dir", cfg.TmpDir, "writable temporary directory")
	flag.StringVar(&cfg.Speaker, "speaker", cfg.Speaker, "speaker name sent to /voice_turn")
	flag.StringVar(&cfg.WakeWord, "wake-word", cfg.WakeWord, "server-side STT wake filter; empty disables")
	flag.StringVar(&cfg.LEDDev, "led-dev", cfg.LEDDev, "IS31FL3236 frame sysfs path")
	flag.StringVar(&cfg.LEDOrder, "led-order", cfg.LEDOrder, "LED frame order: rgb or bgr")
	flag.StringVar(&cfg.TinyCap, "tinycap", cfg.TinyCap, "tinycap binary")
	flag.StringVar(&cfg.TinyPlay, "tinyplay", cfg.TinyPlay, "tinyplay binary")
	flag.Float64Var(&cfg.ThresholdDB, "vad-db", cfg.ThresholdDB, "VAD threshold in dBFS")
	flag.IntVar(&cfg.SilenceMS, "silence-ms", cfg.SilenceMS, "stop after this much silence")
	flag.IntVar(&cfg.MaxRecordS, "max-record", cfg.MaxRecordS, "maximum utterance length in seconds")
	flag.IntVar(&cfg.PollS, "poll", cfg.PollS, "GET /poll interval in seconds")
	flag.IntVar(&cfg.WakeTimeoutS, "wake-timeout", cfg.WakeTimeoutS, "seconds to wait for speech onset")
	flag.IntVar(&cfg.TestSeconds, "test-seconds", cfg.TestSeconds, "microphone test duration")
	flag.BoolVar(&cfg.Continuous, "continuous", cfg.Continuous, "hands-free speech trigger mode")
	flag.BoolVar(&cfg.NoLED, "no-led", cfg.NoLED, "disable LED writes")
	flag.BoolVar(&cfg.TestMic, "test-mic", cfg.TestMic, "capture a short mic test and exit")
	flag.BoolVar(&cfg.ScanButtons, "scan-buttons", cfg.ScanButtons, "print evdev button codes and exit on Ctrl-C")
	flag.BoolVar(&cfg.Verbose, "verbose", cfg.Verbose, "verbose logging")
	flag.Parse()

	if cfg.SilenceMS < 300 {
		cfg.SilenceMS = 300
	}
	if cfg.MaxRecordS < 2 {
		cfg.MaxRecordS = 2
	}
	if cfg.PollS < 1 {
		cfg.PollS = 1
	}
	if cfg.TestSeconds < 1 {
		cfg.TestSeconds = 1
	}
	if cfg.LEDOrder != "bgr" {
		cfg.LEDOrder = "rgb"
	}
	cfg.Server = strings.TrimRight(cfg.Server, "/")
	return cfg
}

func logf(format string, args ...any) {
	prefix := time.Now().Format("15:04:05")
	fmt.Printf("%s "+format+"\n", append([]any{prefix}, args...)...)
}

// --------------------------------------------------------------------------
// main loop
// --------------------------------------------------------------------------

func main() {
	cfg := parseConfig()
	logf("TARS satellite | server=%s cap=%d play=%d continuous=%v wake=%q",
		cfg.Server, cfg.CapDev, cfg.PlayDev, cfg.Continuous, cfg.WakeWord)

	if cfg.ScanButtons {
		ctx, stop := signal.NotifyContext(context.Background(), syscall.SIGINT, syscall.SIGTERM)
		defer stop()
		scanButtons(ctx, cfg)
		return
	}
	if cfg.TestMic {
		if err := testMicrophone(cfg); err != nil {
			logf("mic test failed: %v", err)
			os.Exit(1)
		}
		return
	}

	ctx, stop := signal.NotifyContext(context.Background(), syscall.SIGINT, syscall.SIGTERM)
	defer stop()

	led := newLED(cfg)
	defer led.Close()
	client := newAPIClient(cfg)
	ctl := &captureCtl{}

	var muted atomic.Bool
	var alert atomic.Bool
	pendingCount := 0
	var pendingMu sync.Mutex
	pendingTimers := []string{}

	idleLED := func() {
		switch {
		case muted.Load():
			led.SetMode("muted")
		case alert.Load():
			led.SetMode("alert")
		default:
			led.SetMode("idle")
		}
	}
	idleLED()

	buttonCh := make(chan string, 8)
	go watchButtons(ctx, cfg, buttonCh)
	pollCh := make(chan PollResponse, 1)
	go pollLoop(ctx, cfg, client, pollCh)

	type capResult struct {
		clip   *audioClip
		err    error
		manual bool
	}
	capCh := make(chan capResult, 1)
	capturing := false
	pendingManual := false

	startCapture := func(manual bool) {
		if capturing || muted.Load() {
			return
		}
		capturing = true
		if !manual && alert.Load() {
			led.SetMode("alert")
		} else {
			led.SetMode("listening")
		}
		go func() {
			clip, err := captureUtterance(ctx, cfg, &muted, ctl, manual)
			capCh <- capResult{clip: clip, err: err, manual: manual}
		}()
	}

	addPendingTimers := func(ids []string) {
		pendingMu.Lock()
		defer pendingMu.Unlock()
		seen := map[string]bool{}
		for _, id := range pendingTimers {
			seen[id] = true
		}
		for _, id := range ids {
			if id != "" && !seen[id] {
				pendingTimers = append(pendingTimers, id)
				seen[id] = true
			}
		}
	}

	announceTimers := func() {
		pendingMu.Lock()
		ids := append([]string(nil), pendingTimers...)
		pendingMu.Unlock()
		if len(ids) == 0 || muted.Load() {
			return
		}
		logf("announcing %d expired timer(s)", len(ids))
		led.SetMode("speaking_plain")
		playOffline(cfg, "timer_done.wav")
		for _, id := range ids {
			if err := client.AckTimer(id); err != nil {
				logf("timer ack %s failed: %v", id, err)
			}
		}
		pendingMu.Lock()
		pendingTimers = nil
		pendingMu.Unlock()
		alert.Store(pendingCount > 0)
		idleLED()
	}

	if cfg.Continuous {
		startCapture(false)
	}

	for {
		select {
		case <-ctx.Done():
			ctl.interrupt()
			logf("shutting down")
			return

		case kind := <-buttonCh:
			switch kind {
			case "mute":
				if muted.Load() {
					muted.Store(false)
					logf("mute button: capture armed")
					idleLED()
					if cfg.Continuous {
						startCapture(false)
					}
				} else {
					muted.Store(true)
					logf("mute button: capture stopped")
					led.SetMode("muted")
					ctl.interrupt()
				}
			case "action":
				if muted.Load() {
					logf("action ignored: muted")
					continue
				}
				if capturing {
					pendingManual = true
					ctl.interrupt()
				} else {
					startCapture(true)
				}
			}

		case res := <-capCh:
			capturing = false
			if pendingManual {
				pendingManual = false
				if !muted.Load() {
					startCapture(true)
				}
				continue
			}
			if res.err != nil && !errors.Is(res.err, errInterrupted) && !errors.Is(res.err, context.Canceled) {
				logf("capture: %v", res.err)
			}
			if res.clip != nil {
				if muted.Load() {
					res.clip.Cleanup()
				} else {
					handleTurn(ctx, cfg, client, led, &muted, res.clip, res.manual)
					res.clip.Cleanup()
				}
			} else if res.manual && !muted.Load() {
				logf("no speech captured")
				led.SetMode("denied")
				playOffline(cfg, "err_unclear.wav")
			}
			idleLED()
			announceTimers()
			if cfg.Continuous && !muted.Load() {
				time.Sleep(180 * time.Millisecond)
				startCapture(false)
			}

		case poll := <-pollCh:
			pendingCount = poll.PendingNotifications
			expired := len(poll.ExpiredTimers) > 0
			alert.Store(pendingCount > 0 || expired)
			if expired && !muted.Load() {
				ids := make([]string, 0, len(poll.ExpiredTimers))
				for _, timer := range poll.ExpiredTimers {
					ids = append(ids, timer.ID)
				}
				addPendingTimers(ids)
				if capturing {
					ctl.interrupt()
				} else {
					announceTimers()
				}
			} else if !capturing {
				idleLED()
			}
		}
	}
}

// --------------------------------------------------------------------------
// capture
// --------------------------------------------------------------------------

type audioClip struct {
	Path string
	Dir  string
}

func (c *audioClip) Cleanup() {
	if c != nil && c.Dir != "" {
		_ = os.RemoveAll(c.Dir)
	}
}

type captureCtl struct {
	mu sync.Mutex
	ch chan struct{}
}

func (c *captureCtl) set(ch chan struct{}) {
	c.mu.Lock()
	if c.ch != nil {
		close(c.ch)
	}
	c.ch = ch
	c.mu.Unlock()
}

func (c *captureCtl) clear(ch chan struct{}) {
	c.mu.Lock()
	if c.ch == ch {
		c.ch = nil
	}
	c.mu.Unlock()
}

func (c *captureCtl) interrupt() {
	c.mu.Lock()
	if c.ch != nil {
		close(c.ch)
		c.ch = nil
	}
	c.mu.Unlock()
}

func tempDir(cfg config) (string, error) {
	base := cfg.TmpDir
	if base == "" {
		base = os.TempDir()
	}
	if err := os.MkdirAll(base, 0o777); err != nil {
		base = os.TempDir()
	}
	return os.MkdirTemp(base, "tars-sat-")
}

func tinycapArgs(cfg config, path string, seconds int) []string {
	return []string{
		path,
		"-D", "0",
		"-d", strconv.Itoa(cfg.CapDev),
		"-c", "1",
		"-r", strconv.Itoa(sampleRate),
		"-b", strconv.Itoa(bitsPerSample),
		"-T", strconv.Itoa(seconds),
	}
}

func stopProcess(cmd *exec.Cmd, done <-chan struct{}) {
	select {
	case <-done:
		return
	default:
	}
	if cmd.Process != nil {
		_ = cmd.Process.Signal(os.Interrupt)
	}
	select {
	case <-done:
		return
	case <-time.After(1200 * time.Millisecond):
		if cmd.Process != nil {
			_ = cmd.Process.Kill()
		}
		select {
		case <-done:
		case <-time.After(time.Second):
		}
	}
}

func captureUtterance(
	ctx context.Context,
	cfg config,
	muted *atomic.Bool,
	ctl *captureCtl,
	manual bool,
) (*audioClip, error) {
	if muted.Load() {
		return nil, errMuted
	}
	dir, err := tempDir(cfg)
	if err != nil {
		return nil, err
	}
	rawPath := filepath.Join(dir, "capture.wav")
	seconds := cfg.MaxRecordS + 2
	cmd := exec.Command(cfg.TinyCap, tinycapArgs(cfg, rawPath, seconds)...)
	var stderr bytes.Buffer
	cmd.Stderr = &stderr
	cmd.Stdout = io.Discard
	if err := cmd.Start(); err != nil {
		_ = os.RemoveAll(dir)
		return nil, fmt.Errorf("start tinycap: %w", err)
	}
	done := make(chan struct{})
	var waitErr error
	go func() {
		waitErr = cmd.Wait()
		close(done)
	}()

	cancel := make(chan struct{})
	ctl.set(cancel)
	defer ctl.clear(cancel)

	wakeSeconds := cfg.WakeTimeoutS
	if manual && wakeSeconds < 7 {
		wakeSeconds = 7
	}
	noSpeechDeadline := time.Now().Add(time.Duration(wakeSeconds) * time.Second)
	maxDeadline := time.Now().Add(time.Duration(cfg.MaxRecordS) * time.Second)
	speechStarted := false
	lastVoice := time.Now()
	processed := 0
	ticker := time.NewTicker(50 * time.Millisecond)
	defer ticker.Stop()

monitor:
	for {
		select {
		case <-ctx.Done():
			break monitor
		case <-cancel:
			stopProcess(cmd, done)
			_ = os.RemoveAll(dir)
			return nil, errInterrupted
		case <-done:
			break monitor
		case <-ticker.C:
		}

		data, readErr := os.ReadFile(rawPath)
		if readErr == nil {
			pcm := pcmFromWavBytes(data)
			if len(pcm) > processed {
				end := len(pcm) - (len(pcm)-processed)%frameBytes
				for off := processed; off+frameBytes <= end; off += frameBytes {
					if frameDB(pcm[off:off+frameBytes]) >= cfg.ThresholdDB {
						speechStarted = true
						lastVoice = time.Now()
					}
				}
				processed = end
			}
		}
		now := time.Now()
		if speechStarted && now.Sub(lastVoice) >= time.Duration(cfg.SilenceMS)*time.Millisecond {
			break monitor
		}
		if !speechStarted && now.After(noSpeechDeadline) {
			break monitor
		}
		if now.After(maxDeadline) {
			break monitor
		}
	}

	stopProcess(cmd, done)
	if waitErr != nil && cfg.Verbose {
		logf("tinycap exited: %v %s", waitErr, strings.TrimSpace(stderr.String()))
	}
	data, err := os.ReadFile(rawPath)
	if err != nil {
		_ = os.RemoveAll(dir)
		return nil, fmt.Errorf("read capture: %w", err)
	}
	pcm := pcmFromWavBytes(data)
	if !speechStarted {
		_ = os.RemoveAll(dir)
		return nil, nil
	}
	pcm = trimPCM(pcm, cfg.ThresholdDB, 200, 350)
	if len(pcm) < sampleRate*2*minSpeechMS/1000 {
		_ = os.RemoveAll(dir)
		return nil, nil
	}
	outPath := filepath.Join(dir, "turn.wav")
	if err := writeWAV(outPath, pcm); err != nil {
		_ = os.RemoveAll(dir)
		return nil, err
	}
	return &audioClip{Path: outPath, Dir: dir}, nil
}

func testMicrophone(cfg config) error {
	dir, err := tempDir(cfg)
	if err != nil {
		return err
	}
	defer os.RemoveAll(dir)
	rawPath := filepath.Join(dir, "mic.wav")
	cmd := exec.Command(cfg.TinyCap, tinycapArgs(cfg, rawPath, cfg.TestSeconds)...)
	var stderr bytes.Buffer
	cmd.Stderr = &stderr
	cmd.Stdout = io.Discard
	if err := cmd.Start(); err != nil {
		return fmt.Errorf("start tinycap: %w", err)
	}
	done := make(chan struct{})
	go func() {
		_ = cmd.Wait()
		close(done)
	}()
	select {
	case <-done:
	case <-time.After(time.Duration(cfg.TestSeconds+3) * time.Second):
		stopProcess(cmd, done)
	}
	data, err := os.ReadFile(rawPath)
	if err != nil {
		return fmt.Errorf("read capture: %w (stderr: %s)", err, strings.TrimSpace(stderr.String()))
	}
	pcm := pcmFromWavBytes(data)
	if len(pcm) == 0 {
		return fmt.Errorf("tinycap produced no PCM (stderr: %s)", strings.TrimSpace(stderr.String()))
	}
	duration, rmsDB, peakDB, voiced := analyzePCM(pcm)
	outDir := cfg.OfflineDir
	if err := os.MkdirAll(outDir, 0o777); err != nil {
		outDir = dir
	}
	outPath := filepath.Join(outDir, "test_mic.wav")
	if err := writeWAV(outPath, pcm); err != nil {
		return err
	}
	logf("mic test: %.2fs rms=%.1f dBFS peak=%.1f dBFS voiced_frames=%d", duration, rmsDB, peakDB, voiced)
	logf("wrote %s", outPath)
	return nil
}

// --------------------------------------------------------------------------
// WAV / PCM helpers
// --------------------------------------------------------------------------

func pcmFromWavBytes(data []byte) []byte {
	if len(data) < 12 {
		return nil
	}
	if string(data[:4]) != "RIFF" {
		return data
	}
	offset := 12
	for offset+8 <= len(data) {
		id := string(data[offset : offset+4])
		size := int(binary.LittleEndian.Uint32(data[offset+4 : offset+8]))
		start := offset + 8
		if id == "data" {
			end := start + size
			if size <= 0 || end > len(data) {
				end = len(data)
			}
			return data[start:end]
		}
		if size < 0 {
			break
		}
		offset = start + size
		if size%2 == 1 {
			offset++
		}
	}
	if len(data) > 44 {
		return data[44:]
	}
	return nil
}

func writeWAV(path string, pcm []byte) error {
	header := make([]byte, 44)
	copy(header[0:4], "RIFF")
	binary.LittleEndian.PutUint32(header[4:8], uint32(36+len(pcm)))
	copy(header[8:12], "WAVE")
	copy(header[12:16], "fmt ")
	binary.LittleEndian.PutUint32(header[16:20], 16)
	binary.LittleEndian.PutUint16(header[20:22], 1)
	binary.LittleEndian.PutUint16(header[22:24], channels)
	binary.LittleEndian.PutUint32(header[24:28], sampleRate)
	byteRate := sampleRate * channels * bitsPerSample / 8
	binary.LittleEndian.PutUint32(header[28:32], uint32(byteRate))
	blockAlign := channels * bitsPerSample / 8
	binary.LittleEndian.PutUint16(header[32:34], uint16(blockAlign))
	binary.LittleEndian.PutUint16(header[34:36], bitsPerSample)
	copy(header[36:40], "data")
	binary.LittleEndian.PutUint32(header[40:44], uint32(len(pcm)))
	return os.WriteFile(path, append(header, pcm...), 0o644)
}

func frameDB(frame []byte) float64 {
	samples := len(frame) / 2
	if samples == 0 {
		return -120
	}
	sum := 0.0
	for i := 0; i < samples; i++ {
		value := float64(int16(binary.LittleEndian.Uint16(frame[i*2:]))) / 32768.0
		sum += value * value
	}
	rms := math.Sqrt(sum / float64(samples))
	return 20 * math.Log10(rms+1e-12)
}

func analyzePCM(pcm []byte) (duration, rmsDB, peakDB float64, voiced int) {
	if len(pcm) < 2 {
		return 0, -120, -120, 0
	}
	duration = float64(len(pcm)) / float64(sampleRate*2)
	peak := 0.0
	sum := 0.0
	samples := len(pcm) / 2
	for i := 0; i < samples; i++ {
		value := math.Abs(float64(int16(binary.LittleEndian.Uint16(pcm[i*2:]))) / 32768.0)
		if value > peak {
			peak = value
		}
		sum += value * value
	}
	rmsDB = 20 * math.Log10(math.Sqrt(sum/float64(samples))+1e-12)
	peakDB = 20 * math.Log10(peak+1e-12)
	for off := 0; off+frameBytes <= len(pcm); off += frameBytes {
		if frameDB(pcm[off:off+frameBytes]) >= -45 {
			voiced++
		}
	}
	return
}

func trimPCM(pcm []byte, thresholdDB float64, padBeforeMS, padAfterMS int) []byte {
	if len(pcm) < frameBytes {
		return nil
	}
	first := -1
	last := -1
	frames := 0
	for off := 0; off+frameBytes <= len(pcm); off += frameBytes {
		if frameDB(pcm[off:off+frameBytes]) >= thresholdDB {
			if first < 0 {
				first = frames
			}
			last = frames
		}
		frames++
	}
	if first < 0 {
		return nil
	}
	start := first*frameBytes - sampleRate*2*padBeforeMS/1000
	end := (last+1)*frameBytes + sampleRate*2*padAfterMS/1000
	if start < 0 {
		start = 0
	}
	if end > len(pcm) {
		end = len(pcm)
	}
	if start >= end {
		return nil
	}
	return pcm[start:end]
}

// --------------------------------------------------------------------------
// HTTP client
// --------------------------------------------------------------------------

type apiClient struct {
	cfg  config
	http *http.Client
}

type TurnResponse struct {
	Reply        string `json:"reply"`
	CueLight     bool   `json:"cue_light"`
	AudioURL     string `json:"audio_url"`
	Action       string `json:"action"`
	Blocked      bool   `json:"blocked"`
	EmptySpeech  bool   `json:"empty_speech"`
	Transcript   string `json:"transcript"`
	TTSError     string `json:"tts_error"`
	STTMs        int    `json:"stt_ms"`
	LLMMs        int    `json:"llm_ms"`
	TTSMs        int    `json:"tts_ms"`
	VoiceLatency int    `json:"voice_latency_ms"`
}

type STTResponse struct {
	Transcript  string `json:"transcript"`
	EmptySpeech bool   `json:"empty_speech"`
	STTMs       int    `json:"stt_ms"`
}

type Timer struct {
	ID         string `json:"id"`
	Label      string `json:"label"`
	Expired    bool   `json:"expired"`
	Pending    bool   `json:"pending"`
	RemainingS int    `json:"remaining_s"`
}

type PollResponse struct {
	ExpiredTimers        []Timer `json:"expired_timers"`
	PendingNotifications int     `json:"pending_notifications"`
	HasAlert             bool    `json:"has_alert"`
}

func newAPIClient(cfg config) *apiClient {
	return &apiClient{
		cfg: cfg,
		http: &http.Client{
			Timeout: 120 * time.Second,
		},
	}
}

func (c *apiClient) postMultipart(path string, fields map[string]string, audioPath string) ([]byte, error) {
	var body bytes.Buffer
	writer := multipart.NewWriter(&body)
	if audioPath != "" {
		file, err := os.Open(audioPath)
		if err != nil {
			return nil, err
		}
		part, err := writer.CreateFormFile("audio", filepath.Base(audioPath))
		if err != nil {
			file.Close()
			return nil, err
		}
		if _, err := io.Copy(part, file); err != nil {
			file.Close()
			return nil, err
		}
		file.Close()
	}
	for key, value := range fields {
		_ = writer.WriteField(key, value)
	}
	if err := writer.Close(); err != nil {
		return nil, err
	}
	req, err := http.NewRequest(http.MethodPost, c.cfg.Server+path, &body)
	if err != nil {
		return nil, err
	}
	req.Header.Set("Content-Type", writer.FormDataContentType())
	resp, err := c.http.Do(req)
	if err != nil {
		return nil, err
	}
	defer resp.Body.Close()
	payload, err := io.ReadAll(io.LimitReader(resp.Body, 4<<20))
	if err != nil {
		return nil, err
	}
	if resp.StatusCode >= 300 {
		return nil, fmt.Errorf("%s HTTP %d: %s", path, resp.StatusCode, strings.TrimSpace(string(payload)))
	}
	return payload, nil
}

func (c *apiClient) VoiceTurn(audioPath, speaker, source string) (*TurnResponse, error) {
	payload, err := c.postMultipart("/voice_turn", map[string]string{
		"speaker":  speaker,
		"source":   source,
		"skip_tts": "false",
	}, audioPath)
	if err != nil {
		return nil, err
	}
	var turn TurnResponse
	if err := json.Unmarshal(payload, &turn); err != nil {
		return nil, fmt.Errorf("decode /voice_turn: %w", err)
	}
	return &turn, nil
}

func (c *apiClient) Transcribe(audioPath string) (*STTResponse, error) {
	payload, err := c.postMultipart("/stt", nil, audioPath)
	if err != nil {
		return nil, err
	}
	var result STTResponse
	if err := json.Unmarshal(payload, &result); err != nil {
		return nil, fmt.Errorf("decode /stt: %w", err)
	}
	return &result, nil
}

func (c *apiClient) Poll() (*PollResponse, error) {
	ctx, cancel := context.WithTimeout(context.Background(), 6*time.Second)
	defer cancel()
	req, err := http.NewRequestWithContext(ctx, http.MethodGet, c.cfg.Server+"/poll", nil)
	if err != nil {
		return nil, err
	}
	resp, err := c.http.Do(req)
	if err != nil {
		return nil, err
	}
	defer resp.Body.Close()
	payload, err := io.ReadAll(io.LimitReader(resp.Body, 1<<20))
	if err != nil {
		return nil, err
	}
	if resp.StatusCode >= 300 {
		return nil, fmt.Errorf("/poll HTTP %d", resp.StatusCode)
	}
	var result PollResponse
	if err := json.Unmarshal(payload, &result); err != nil {
		return nil, err
	}
	return &result, nil
}

func (c *apiClient) AckTimer(id string) error {
	ctx, cancel := context.WithTimeout(context.Background(), 6*time.Second)
	defer cancel()
	req, err := http.NewRequestWithContext(
		ctx,
		http.MethodPost,
		c.cfg.Server+"/timers/"+url.PathEscape(id)+"/ack",
		nil,
	)
	if err != nil {
		return err
	}
	resp, err := c.http.Do(req)
	if err != nil {
		return err
	}
	defer resp.Body.Close()
	if resp.StatusCode >= 300 {
		return fmt.Errorf("ack %s HTTP %d", id, resp.StatusCode)
	}
	return nil
}

func (c *apiClient) DownloadAudio(rawURL, dst string) (string, error) {
	base, err := url.Parse(c.cfg.Server + "/")
	if err != nil {
		return "", err
	}
	ref, err := url.Parse(rawURL)
	if err != nil {
		return "", err
	}
	target := base.ResolveReference(ref).String()
	resp, err := c.http.Get(target)
	if err != nil {
		return "", err
	}
	defer resp.Body.Close()
	if resp.StatusCode >= 300 {
		return "", fmt.Errorf("audio HTTP %d", resp.StatusCode)
	}
	file, err := os.Create(dst)
	if err != nil {
		return "", err
	}
	defer file.Close()
	if _, err := io.Copy(file, resp.Body); err != nil {
		return "", err
	}
	return dst, nil
}

// --------------------------------------------------------------------------
// turn handling
// --------------------------------------------------------------------------

func handleTurn(
	ctx context.Context,
	cfg config,
	client *apiClient,
	led *ledController,
	muted *atomic.Bool,
	clip *audioClip,
	manual bool,
) {
	if muted.Load() {
		return
	}
	if !manual && cfg.WakeWord != "" {
		stt, err := client.Transcribe(clip.Path)
		if err != nil {
			logf("wake STT failed: %v", err)
			led.SetMode("denied")
			playOffline(cfg, "err_offline.wav")
			return
		}
		transcript := strings.ToLower(strings.TrimSpace(stt.Transcript))
		wake := strings.ToLower(strings.TrimSpace(cfg.WakeWord))
		if !strings.Contains(transcript, wake) {
			if cfg.Verbose {
				logf("wake filter ignored: %q", stt.Transcript)
			}
			return
		}
		logf("wake: %q", stt.Transcript)
	}

	playOffline(cfg, "ack_listening.wav")
	led.SetMode("thinking")
	turn, err := client.VoiceTurn(clip.Path, cfg.Speaker, "echo_dot")
	if err != nil {
		logf("voice turn failed: %v", err)
		led.SetMode("denied")
		playOffline(cfg, "err_offline.wav")
		return
	}
	logf("turn transcript=%q reply=%q action=%q blocked=%v stt=%dms llm=%dms tts=%dms",
		turn.Transcript, turn.Reply, turn.Action, turn.Blocked, turn.STTMs, turn.LLMMs, turn.TTSMs)

	if turn.EmptySpeech {
		led.SetMode("denied")
		playOffline(cfg, "err_unclear.wav")
		return
	}

	replyPath := ""
	if turn.AudioURL != "" {
		replyPath, err = client.DownloadAudio(turn.AudioURL, filepath.Join(clip.Dir, "reply.wav"))
		if err != nil {
			logf("reply audio download failed: %v", err)
		}
	}

	switch {
	case turn.Action == "mute_device":
		led.SetMode("denied")
	case turn.Blocked:
		led.SetMode("denied")
	case turn.CueLight:
		led.SetMode("speaking")
	default:
		led.SetMode("speaking_plain")
	}

	if replyPath != "" {
		if err := playWAV(cfg, replyPath); err != nil {
			logf("playback failed: %v", err)
		}
	} else {
		switch {
		case turn.Action == "mute_device":
			playOffline(cfg, "muted.wav")
		case turn.Blocked:
			name := "rbac_denied.wav"
			if strings.EqualFold(cfg.Speaker, "Leo") {
				name = "rbac_leo.wav"
			}
			playOffline(cfg, name)
		case turn.TTSError != "":
			logf("TTS error: %s", turn.TTSError)
			playOffline(cfg, "err_unclear.wav")
		default:
			logf("no reply audio (reply was %q)", turn.Reply)
		}
	}

	if turn.Action == "mute_device" {
		muted.Store(true)
		led.SetMode("muted")
		logf("voice mute: capture stopped; press the physical mute button to re-arm")
	}
}

// --------------------------------------------------------------------------
// polling
// --------------------------------------------------------------------------

func pollLoop(ctx context.Context, cfg config, client *apiClient, out chan<- PollResponse) {
	ticker := time.NewTicker(time.Duration(cfg.PollS) * time.Second)
	defer ticker.Stop()
	lastErr := ""
	for {
		poll, err := client.Poll()
		if err != nil {
			if err.Error() != lastErr {
				logf("poll failed: %v", err)
				lastErr = err.Error()
			}
		} else {
			lastErr = ""
			select {
			case out <- *poll:
			default:
			}
		}
		select {
		case <-ctx.Done():
			return
		case <-ticker.C:
		}
	}
}

// --------------------------------------------------------------------------
// audio playback
// --------------------------------------------------------------------------

func playOffline(cfg config, name string) {
	path := filepath.Join(cfg.OfflineDir, name)
	if _, err := os.Stat(path); err != nil {
		logf("offline clip missing: %s", path)
		return
	}
	if err := playWAV(cfg, path); err != nil {
		logf("play %s failed: %v", name, err)
	}
}

func playWAV(cfg config, path string) error {
	attempts := [][]string{
		{path, "-D", "0", "-d", strconv.Itoa(cfg.PlayDev)},
		{"-D", "0", "-d", strconv.Itoa(cfg.PlayDev), path},
	}
	var lastErr error
	for _, args := range attempts {
		ctx, cancel := context.WithTimeout(context.Background(), 90*time.Second)
		cmd := exec.CommandContext(ctx, cfg.TinyPlay, args...)
		var stderr bytes.Buffer
		cmd.Stdout = io.Discard
		cmd.Stderr = &stderr
		err := cmd.Run()
		cancel()
		if err == nil {
			return nil
		}
		lastErr = fmt.Errorf("%v: %s", err, strings.TrimSpace(stderr.String()))
	}
	return lastErr
}

// --------------------------------------------------------------------------
// evdev buttons
// --------------------------------------------------------------------------

func linuxEventSize() int {
	return int(unsafe.Sizeof(syscall.Timeval{})) + 8
}

func classifyButton(code uint16) string {
	switch code {
	case 113, 248: // KEY_MUTE, KEY_MICMUTE
		return "mute"
	case 28, 96, 164, 172, 352, 353: // ENTER, KPENTER, PLAYPAUSE, HOMEPAGE, OK, SELECT
		return "action"
	}
	return ""
}

func keyName(code uint16) string {
	names := map[uint16]string{
		28:  "KEY_ENTER",
		96:  "KEY_KPENTER",
		113: "KEY_MUTE",
		114: "KEY_VOLUMEDOWN",
		115: "KEY_VOLUMEUP",
		116: "KEY_POWER",
		158: "KEY_BACK",
		164: "KEY_PLAYPAUSE",
		172: "KEY_HOMEPAGE",
		248: "KEY_MICMUTE",
		352: "KEY_OK",
		353: "KEY_SELECT",
	}
	if name, ok := names[code]; ok {
		return name
	}
	return fmt.Sprintf("KEY_%d", code)
}

func scanButtons(ctx context.Context, cfg config) {
	paths, err := filepath.Glob(filepath.Join(cfg.EventDir, "event*"))
	if err != nil || len(paths) == 0 {
		logf("no evdev devices under %s", cfg.EventDir)
		return
	}
	logf("scanning %d evdev device(s); press a button, Ctrl-C to stop", len(paths))
	for _, path := range paths {
		go readEvents(ctx, path, nil, true)
	}
	<-ctx.Done()
}

func watchButtons(ctx context.Context, cfg config, out chan<- string) {
	paths, err := filepath.Glob(filepath.Join(cfg.EventDir, "event*"))
	if err != nil || len(paths) == 0 {
		logf("warning: no evdev devices under %s; button input disabled", cfg.EventDir)
		return
	}
	if cfg.Verbose {
		logf("watching %d evdev device(s) for action/mute buttons", len(paths))
	}
	for _, path := range paths {
		go readEvents(ctx, path, out, false)
	}
	<-ctx.Done()
}

func readEvents(ctx context.Context, path string, out chan<- string, scan bool) {
	file, err := os.Open(path)
	if err != nil {
		if scan {
			logf("%s: %v", path, err)
		}
		return
	}
	defer file.Close()
	buf := make([]byte, linuxEventSize())
	tvOffset := int(unsafe.Sizeof(syscall.Timeval{}))
	lastCode := uint16(0)
	lastAt := time.Time{}
	for {
		if _, err := io.ReadFull(file, buf); err != nil {
			if ctx.Err() != nil {
				return
			}
			if scan {
				logf("%s: read stopped: %v", path, err)
			}
			return
		}
		evType := binary.LittleEndian.Uint16(buf[tvOffset : tvOffset+2])
		code := binary.LittleEndian.Uint16(buf[tvOffset+2 : tvOffset+4])
		value := int32(binary.LittleEndian.Uint32(buf[tvOffset+4 : tvOffset+8]))
		if scan && evType == 1 {
			logf("%s type=%d code=%d (%s) value=%d", filepath.Base(path), evType, code, keyName(code), value)
		}
		if evType != 1 || value != 1 {
			continue
		}
		if code == lastCode && time.Since(lastAt) < 250*time.Millisecond {
			continue
		}
		lastCode = code
		lastAt = time.Now()
		kind := classifyButton(code)
		if kind == "" {
			continue
		}
		if scan {
			logf("  -> classified as %s", kind)
			continue
		}
		select {
		case out <- kind:
		default:
		}
	}
}

// --------------------------------------------------------------------------
// LED ring
// --------------------------------------------------------------------------

type ledController struct {
	dev      string
	order    string
	noLED    bool
	mu       sync.Mutex
	writeMu  sync.Mutex
	stop     chan struct{}
	mode     string
	fallback sync.Once
}

func newLED(cfg config) *ledController {
	return &ledController{
		dev:   cfg.LEDDev,
		order: cfg.LEDOrder,
		noLED: cfg.NoLED,
	}
}

func (l *ledController) SetMode(mode string) {
	l.mu.Lock()
	if l.mode == mode && l.stop != nil {
		l.mu.Unlock()
		return
	}
	if l.stop != nil {
		close(l.stop)
		l.stop = nil
	}
	l.mode = mode
	if l.noLED {
		l.mu.Unlock()
		return
	}
	if mode == "off" || mode == "idle" {
		l.mu.Unlock()
		l.write(make([]byte, ledCount*3))
		return
	}
	stop := make(chan struct{})
	l.stop = stop
	l.mu.Unlock()
	go l.animate(mode, stop)
}

func (l *ledController) Close() {
	l.SetMode("off")
}

func (l *ledController) animate(mode string, stop chan struct{}) {
	ticker := time.NewTicker(80 * time.Millisecond)
	defer ticker.Stop()
	phase := 0.0
	for {
		select {
		case <-stop:
			return
		case <-ticker.C:
			l.write(l.frame(mode, phase))
			phase += 0.16
		}
	}
}

func (l *ledController) frame(mode string, phase float64) []byte {
	frame := make([]byte, ledCount*3)
	set := func(index int, r, g, b, intensity float64) {
		if index < 0 || index >= ledCount {
			return
		}
		r = clamp255(r * intensity)
		g = clamp255(g * intensity)
		b = clamp255(b * intensity)
		offset := index * 3
		if l.order == "bgr" {
			frame[offset+0] = byte(b)
			frame[offset+1] = byte(g)
			frame[offset+2] = byte(r)
		} else {
			frame[offset+0] = byte(r)
			frame[offset+1] = byte(g)
			frame[offset+2] = byte(b)
		}
	}
	switch mode {
	case "alert":
		intensity := 0.20 + 0.45*(0.5+0.5*math.Sin(phase*1.2))
		for i := 0; i < ledCount; i++ {
			set(i, 255, 120, 0, intensity)
		}
	case "listening":
		for i := 0; i < ledCount; i++ {
			set(i, 0, 200, 255, 0.90)
		}
	case "thinking":
		head := int(phase*3) % ledCount
		for i := 0; i < ledCount; i++ {
			distance := (i - head + ledCount) % ledCount
			if distance == 0 {
				set(i, 255, 255, 255, 0.95)
			} else if distance <= 2 {
				set(i, 0, 80, 255, 0.55-0.15*float64(distance))
			} else {
				set(i, 0, 40, 160, 0.10)
			}
		}
	case "speaking":
		intensity := 0.45 + 0.50*(0.5+0.5*math.Sin(phase*4.2))
		for i := 0; i < ledCount; i++ {
			set(i, 255, 255, 255, intensity)
		}
	case "speaking_plain":
		for i := 0; i < ledCount; i++ {
			set(i, 80, 160, 255, 0.42)
		}
	case "denied":
		intensity := 0.05
		if math.Sin(phase*5.0) > 0 {
			intensity = 0.85
		}
		for i := 0; i < ledCount; i++ {
			set(i, 255, 0, 0, intensity)
		}
	case "muted":
		for i := 0; i < ledCount; i++ {
			set(i, 255, 0, 0, 0.30)
		}
	default: // idle/off
		return frame
	}
	return frame
}

func clamp255(value float64) float64 {
	if value < 0 {
		return 0
	}
	if value > 255 {
		return 255
	}
	return value
}

func (l *ledController) write(frame []byte) {
	if l.noLED || l.dev == "" {
		return
	}
	l.writeMu.Lock()
	defer l.writeMu.Unlock()
	if err := os.WriteFile(l.dev, frame, 0o644); err == nil {
		return
	}
	// Some kernels expose 12 brightness bytes rather than 36 RGB bytes.
	brightness := make([]byte, ledCount)
	for i := 0; i < ledCount; i++ {
		r := frame[i*3]
		g := frame[i*3+1]
		b := frame[i*3+2]
		value := r
		if g > value {
			value = g
		}
		if b > value {
			value = b
		}
		brightness[i] = value
	}
	if err := os.WriteFile(l.dev, brightness, 0o644); err == nil {
		return
	}
	l.fallback.Do(func() {
		logf("LED frame %s is not writable; trying led-resources fallback", l.dev)
		l.playAnimationFallback()
	})
}

func (l *ledController) playAnimationFallback() {
	dirs := []string{"/system/etc/led-resources", "/vendor/etc/led-resources"}
	for _, dir := range dirs {
		entries, err := os.ReadDir(dir)
		if err != nil {
			continue
		}
		mode := l.mode
		for _, entry := range entries {
			name := strings.ToLower(entry.Name())
			if !strings.Contains(name, mode) {
				continue
			}
			data, err := os.ReadFile(filepath.Join(dir, entry.Name()))
			if err != nil {
				continue
			}
			if err := os.WriteFile(l.dev, data, 0o644); err == nil {
				logf("LED animation fallback: %s", entry.Name())
				return
			}
		}
	}
	logf("LED ring unavailable; continuing with log-only status")
}
