// Forced in front of every gme source (-include): only the SPC emulator is built, and
// every write to the S-DSP's registers goes to spc2wav's log (studio view).
#ifndef SPC2WAV_CONFIG_H
#define SPC2WAV_CONFIG_H
#define GME_TYPES_H                 // replaces gme's own gme_types.h (all emulators)
#define USE_GME_SPC
#define BLARGG_LITTLE_ENDIAN 1
void spc2wav_dsp_write(long time, int reg, int data);
#define SPC_DSP_WRITE_HOOK(time, reg, data) spc2wav_dsp_write((long) (time), (reg), (data))
#endif
