// spc2wav: SNES SPC files through blargg's SPC emulator (Game_Music_Emu's Snes_Spc).
//
//   spc2wav [options] in.spc out.wav|-
//     --seconds=S   length to render (default 180)
//     --rate=N      output sample rate (default 44100; the S-DSP's own rate is 32000)
//     --mask=N      voices to mute (bit 0 = voice 1 ... bit 7 = voice 8)
//     --mute-file=F a file holding such a mask, read again whenever it changes while
//                   rendering (live muting from the studio view)
//     --filter      the SNES's output filter (gme's "accuracy" mode for SPC)
//     --log=FILE    no audio: write every S-DSP register write as "clock reg value"
//                   (clock = SPC700 cycles, 1024000 a second) for the studio view
//
// The WAV header says "unknown length" (0xFFFFFFFF) when streaming to stdout.
//
// gme runs the S-DSP at its own 32 kHz and resamples to the rate asked for with a ratio
// it rounds (to 44.1 kHz: 0.2 % fast, a third of a second over two minutes, so the music
// ran ahead of its notes). Here gme stays at 32 kHz and the exact ratio is done below.
#include <cmath>
#include <cstdio>
#include <cstdlib>
#include <cstring>
#include <numeric>
#include <sys/stat.h>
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

// Exact-ratio resampling, 32 kHz -> rate: polyphase windowed sinc (Kaiser), L/M = rate /
// 32000 in lowest terms, 16 input samples either side, cut off just below the lower
// Nyquist frequency.
class Resampler {
public:
	Resampler(int in_rate, int out_rate)
	{
		int g = std::gcd(in_rate, out_rate);
		L = out_rate / g; M = in_rate / g;
		double cut = 0.92 * std::min(1.0, (double) L / M);
		h.resize((size_t) L * 2 * K);
		for (int p = 0; p < L; p++) {
			double frac = (double) p / L, sum = 0;
			for (int j = 0; j < 2 * K; j++) {
				double tau = frac - (j - K + 1);           // input sample (base - K + 1 + j)
				double x = M_PI * tau * cut;
				double sinc = tau == 0 ? 1 : std::sin(x) / x;
				double w = std::fabs(tau) >= K ? 0 : bessel0(8.0 * std::sqrt(1 - (tau / K) * (tau / K))) / bessel0(8.0);
				h[(size_t) p * 2 * K + j] = cut * sinc * w;
				sum += cut * sinc * w;
			}
			for (int j = 0; j < 2 * K; j++)
				h[(size_t) p * 2 * K + j] /= sum;              // no change in level
		}
		in.assign(2 * (K - 1), 0.0f);                          // silence before the start
	}
	// add input (stereo, interleaved); returns the output it makes (interleaved)
	void run(const short* x, int frames, std::vector<short>& out)
	{
		out.clear();
		in.insert(in.end(), x, x + 2 * frames);
		long have = (long) in.size() / 2;
		for (;;) {
			long long num = (long long) n * M;
			long base = (long) (num / L) - consumed;               // input frame at or before
			int phase = (int) (num % L);
			if (base + 2 * K > have)                        // needs input frames base .. base + 2K - 1
				break;
			const float* hp = &h[(size_t) phase * 2 * K];
			const float* xp = &in[(size_t) (base) * 2];            // (K - 1 frames of history)
			float l = 0, r = 0;
			for (int j = 0; j < 2 * K; j++) { l += hp[j] * xp[2 * j]; r += hp[j] * xp[2 * j + 1]; }
			out.push_back(clip(l)); out.push_back(clip(r));
			n++;
		}
		long drop = (long) ((long long) n * M / L) - consumed - 1;  // keep what is still needed
		if (drop > 4096) {
			in.erase(in.begin(), in.begin() + 2 * drop);
			consumed += drop;
		}
	}
private:
	static const int K = 16;
	int L, M;
	std::vector<float> h, in;
	long long n = 0;               // output frames made
	long consumed = 0;             // input frames dropped from the front
	static short clip(float v) { return (short) std::lrint(std::fmax(-32768.0f, std::fmin(32767.0f, v))); }
	static double bessel0(double x)
	{
		double sum = 1, term = 1;
		for (int k = 1; k < 30; k++) { term *= (x / (2 * k)) * (x / (2 * k)); sum += term; }
		return sum;
	}
};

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

// --mute-file: the mask in the file, or -1 while it is unchanged (or unreadable)
static int poll_mask(char const* path)
{
	static struct stat last;
	struct stat st;
	if (!path || stat(path, &st)) return -1;
	if (st.st_mtim.tv_sec == last.st_mtim.tv_sec && st.st_mtim.tv_nsec == last.st_mtim.tv_nsec
	    && st.st_size == last.st_size) return -1;
	last = st;
	FILE* f = std::fopen(path, "rb");
	if (!f) return -1;
	char b[32] = {};
	size_t n = std::fread(b, 1, sizeof b - 1, f);
	std::fclose(f);
	b[n] = 0;
	return std::atoi(b) & 0xFF;
}

int main(int argc, char** argv)
{
	double seconds = 180; int rate = 44100, mask = 0; bool filter = false;
	char const* logp = nullptr; char const* mute_file = nullptr; std::vector<char const*> files;
	for (int i = 1; i < argc; i++) {
		std::string a = argv[i];
		if (a.rfind("--seconds=", 0) == 0) seconds = std::atof(a.c_str() + 10);
		else if (a.rfind("--rate=", 0) == 0) rate = std::atoi(a.c_str() + 7);
		else if (a.rfind("--mask=", 0) == 0) mask = std::atoi(a.c_str() + 7);
		else if (a.rfind("--mute-file=", 0) == 0) mute_file = argv[i] + 12;
		else if (a == "--filter") filter = true;
		else if (a.rfind("--log=", 0) == 0) logp = argv[i] + 6;
		else files.push_back(argv[i]);
	}
	if (files.size() != (logp ? 1u : 2u) || seconds <= 0 || rate < 8000) {
		std::fprintf(stderr, "usage: spc2wav [--seconds=S] [--rate=N] [--mask=N] [--mute-file=F] [--filter] in.spc out.wav|-\n"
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
	if (gme_err_t err = gme_open_data(data.data(), (long) data.size(), &emu, Snes_Spc::sample_rate)) {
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
	Resampler rs(Snes_Spc::sample_rate, rate);
	std::vector<short> res;
	bool same = rate == Snes_Spc::sample_rate;
	for (long left = frames; left > 0; ) {
		int m = poll_mask(mute_file);
		if (m >= 0) gme_mute_voices(emu, m);
		if (gme_err_t err = gme_play(emu, 4096 * 2, buf)) { std::fprintf(stderr, "spc2wav: %s\n", err); break; }
		if (same)
			res.assign(buf, buf + 2 * 4096);
		else
			rs.run(buf, 4096, res);
		long n = std::min<long>(left, (long) res.size() / 2);
		if (n && std::fwrite(res.data(), 4, n, out) != (size_t) n) break;     // the reader went away
		left -= n;
	}
	gme_delete(emu);
	if (!to_stdout) std::fclose(out);
	return 0;
}
