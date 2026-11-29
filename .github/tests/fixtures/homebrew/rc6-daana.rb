class Daana < Formula
  desc "Command-line interface for the Daana platform"
  homepage "https://daana.dev"
  url "https://github.com/daana-code/daana/releases/download/v1.0.0-rc.6/daana-cli_1.0.0-rc.6_darwin_arm64.tar.gz"
  version "1.0.0-rc.6"
  sha256 "1c5e7d5f5dd0d88c7579a244c8e4608255245eb9b58f75409fe059bdb3330d71"
  license :cannot_represent

  on_macos do
    depends_on arch: :arm64
  end

  on_linux do
    on_arm do
      url "https://github.com/daana-code/daana/releases/download/v1.0.0-rc.6/daana-cli_1.0.0-rc.6_linux_arm64.tar.gz"
      sha256 "f32d6cd32a05f22068ee508065e2a95ba1b4b9f8e6a451968ff4bae117ea110b"
    end

    on_intel do
      url "https://github.com/daana-code/daana/releases/download/v1.0.0-rc.6/daana-cli_1.0.0-rc.6_linux_amd64.tar.gz"
      sha256 "c4b30146f75e3b109223e3d5e34d84557ebb500cdbb624dae50045569a408aab"
    end
  end

  def install
    bin.install "daana"
  end

  test do
    assert_match version.to_s, shell_output("#{bin}/daana --version")
  end
end
