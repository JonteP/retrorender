# Builds spc2wav against a Game_Music_Emu checkout (the Dockerfile pins the commit):
#
#   make GME=../game-music-emu
#
# Only gme's SPC emulator is compiled in (config.h), with its S-DSP write hook on.

GME ?= ../game-music-emu
CXX ?= c++
OUT ?= build
CXXFLAGS += -O2 -w -I$(GME)/gme -include config.h -I.

SRC = gme.cpp Music_Emu.cpp Gme_File.cpp Data_Reader.cpp M3u_Playlist.cpp Effects_Buffer.cpp Multi_Buffer.cpp Blip_Buffer.cpp \
      Spc_Emu.cpp Snes_Spc.cpp Spc_Cpu.cpp Spc_Dsp.cpp Spc_Filter.cpp Fir_Resampler.cpp
OBJS = $(OUT)/spc2wav.o $(addprefix $(OUT)/gme/,$(SRC:.cpp=.o))

all: $(OUT)/spc2wav

$(OUT)/spc2wav: $(OBJS)
	$(CXX) -o $@ $(OBJS)

$(OUT)/spc2wav.o: spc2wav.cpp config.h
	@mkdir -p $(OUT)
	$(CXX) $(CXXFLAGS) -c $< -o $@

$(OUT)/gme/%.o: $(GME)/gme/%.cpp config.h
	@mkdir -p $(dir $@)
	$(CXX) $(CXXFLAGS) -c $< -o $@

clean:
	rm -rf $(OUT)
