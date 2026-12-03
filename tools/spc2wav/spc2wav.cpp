// spc2wav: SNES SPC files through blargg's SPC emulator (Game_Music_Emu's Snes_Spc).
//
//   spc2wav [options] in.spc out.wav|-
//     --seconds=S   length to render (default 180)
//     --rate=N      output sample rate (default 44100; the S-DSP's own rate is 32000)
//     --mask=N      voices to mute (bit 0 = voice 1 ... bit 7 = voice 8)
//     --filter      the SNES's output filter (gme's "accuracy" mode for SPC)
//     --log=FILE    no audio: write every S-DSP register write as "clock reg value"
//                   (clock = SPC700 cycles, 1024000 a second) for the studio view
//
// The WAV header says "unknown length" (0xFFFFFFFF) when streaming to stdout.
#include <cstdio>
#include <cstdlib>
#include <cstring>
#include <string>
#include <vector>

#include "gme.h"
#include "Snes_Spc.h"

static FILE* g_log = nullptr;
static long long g_base = 0;          // SPC clocks before the current play() call

void spc2wav_dsp_write(long time, int reg, int data)
{
	if (g_log)
		std::fprintf(g_log, "%lld %02x %02x\n", g_base + time, reg & 0xFF, data & 0xFF);
}

static void put32(unsigned char* p, unsigned v) { p[0] = v; p[1] = v >> 8; p[2] = v >> 16; p[3] = v >> 24; }

static void wav_header(FILE* f, int rate, long frames)
{
	unsigned data = frames < 0 ? 0xFFFFFFFFu - 36 : (unsigned) frames * 4;
	unsigned char h[44];
	std::memcpy(h, "RIFF", 4); put32(h + 4, data + 36); std::memcpy(h + 8, "WAVEfmt ", 8);
	put32(h + 16, 16); h[20] = 1; h[21] = 0; h[22] = 2; h[23] = 0; put32(h + 24, rate);
	put32(h + 28, rate * 4); h[32] = 4; h[33] = 0; h[34] = 16; h[35] = 0;
	std::memcpy(h + 36, "data", 4); put32(h + 40, data);
	std::fwrite(h, 1, 44, f);
}

static int log_writes(std::vector<char> const& data, double seconds, char const* path)
{
	g_log = std::fopen(path, "w");
	if (!g_log) { std::fprintf(stderr, "spc2wav: cannot write %s\n", path); return 1; }
	static Snes_Spc spc;
	if (spc.init() || spc.load_spc(data.data(), (long) data.size())) {
		std::fprintf(stderr, "spc2wav: not an SPC file\n");
		return 1;
	}
	spc.clear_echo();
	long left = (long) (seconds * Snes_Spc::sample_rate);
	static Snes_Spc::sample_t buf[2 * 1024];
	while (left > 0) {
		int n = left > 1024 ? 1024 : (int) left;
		spc.play(n * 2, buf);
		g_base += (long long) n * (Snes_Spc::clock_rate / Snes_Spc::sample_rate);
		left -= n;
	}
	std::fclose(g_log);
	return 0;
}

int main(int argc, char** argv)
{
	double seconds = 180; int rate = 44100, mask = 0; bool filter = false;
	char const* logp = nullptr; std::vector<char const*> files;
	for (int i = 1; i < argc; i++) {
		std::string a = argv[i];
		if (a.rfind("--seconds=", 0) == 0) seconds = std::atof(a.c_str() + 10);
		else if (a.rfind("--rate=", 0) == 0) rate = std::atoi(a.c_str() + 7);
		else if (a.rfind("--mask=", 0) == 0) mask = std::atoi(a.c_str() + 7);
		else if (a == "--filter") filter = true;
		else if (a.rfind("--log=", 0) == 0) logp = argv[i] + 6;
		else files.push_back(argv[i]);
	}
	if (files.size() != (logp ? 1u : 2u) || seconds <= 0 || rate < 8000) {
		std::fprintf(stderr, "usage: spc2wav [--seconds=S] [--rate=N] [--mask=N] [--filter] in.spc out.wav|-\n"
		                     "       spc2wav --log=FILE [--seconds=S] in.spc\n");
		return 2;
	}
	FILE* in = std::fopen(files[0], "rb");
	if (!in) { std::fprintf(stderr, "spc2wav: cannot read %s\n", files[0]); return 1; }
	std::vector<char> data;
	char chunk[65536]; size_t got;
	while ((got = std::fread(chunk, 1, sizeof chunk, in)) > 0) data.insert(data.end(), chunk, chunk + got);
	std::fclose(in);
	if (logp)
		return log_writes(data, seconds, logp);

	Music_Emu* emu = nullptr;
	if (gme_err_t err = gme_open_data(data.data(), (long) data.size(), &emu, rate)) {
		std::fprintf(stderr, "spc2wav: %s\n", err);
		return 1;
	}
	gme_set_autoload_playback_limit(emu, 0);     // no fade of its own: the caller sets the length
	gme_ignore_silence(emu, 1);
	gme_enable_accuracy(emu, filter ? 1 : 0);
	gme_mute_voices(emu, mask);
	if (gme_err_t err = gme_start_track(emu, 0)) {
		std::fprintf(stderr, "spc2wav: %s\n", err);
		return 1;
	}
	bool to_stdout = std::strcmp(files[1], "-") == 0;
	FILE* out = to_stdout ? stdout : std::fopen(files[1], "wb");
	if (!out) { std::fprintf(stderr, "spc2wav: cannot write %s\n", files[1]); return 1; }
	long frames = (long) (seconds * rate);
	wav_header(out, rate, to_stdout ? -1 : frames);
	static short buf[2 * 4096];
	for (long left = frames; left > 0; ) {
		int n = left > 4096 ? 4096 : (int) left;
		if (gme_err_t err = gme_play(emu, n * 2, buf)) { std::fprintf(stderr, "spc2wav: %s\n", err); break; }
		if (std::fwrite(buf, 4, n, out) != (size_t) n) break;     // the reader went away
		left -= n;
	}
	gme_delete(emu);
	if (!to_stdout) std::fclose(out);
	return 0;
}
