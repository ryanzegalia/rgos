Add-Type -AssemblyName System.Speech
param([string]$out = (Join-Path $PSScriptRoot "probes"))
New-Item -ItemType Directory -Force -Path $out | Out-Null

# slug = filename stem; text = what a human would actually SAY at the mic
$probes = @(
    @{ slug = "mario-world";     text = "super mario world" },
    @{ slug = "zelda-lttp";      text = "zelda a link to the past" },
    @{ slug = "doom";            text = "doom" },
    @{ slug = "ff7";             text = "final fantasy seven" },
    @{ slug = "mario-kart-ds";   text = "mario kart d s" },
    @{ slug = "pokemon-emerald"; text = "pokemon emerald" },
    @{ slug = "super-metroid";   text = "super metroid" },
    @{ slug = "sotn";            text = "castlevania symphony of the night" },
    @{ slug = "sf2";             text = "street fighter two" },
    @{ slug = "sonic2";          text = "sonic the hedgehog two" },
    @{ slug = "chrono-trigger";  text = "chrono trigger" },
    @{ slug = "earthbound";      text = "earthbound" },
    @{ slug = "golden-sun";      text = "golden sun" },
    @{ slug = "advance-wars";    text = "advance wars" },
    @{ slug = "kirby-superstar"; text = "kirby super star" },
    @{ slug = "terranigma";      text = "terranigma" },
    @{ slug = "actraiser";       text = "actraiser" },
    @{ slug = "klonoa";          text = "klonoa" },
    @{ slug = "shantae";         text = "shantae" },
    @{ slug = "alundra";         text = "alundra" }
)

$synth = New-Object System.Speech.Synthesis.SpeechSynthesizer
$voices = $synth.GetInstalledVoices() | Where-Object { $_.Enabled } | ForEach-Object { $_.VoiceInfo.Name }
Write-Host "Installed voices: $($voices -join ', ')"

# prefer one female + one male; fall back to whatever exists
$want = @()
$zira = $voices | Where-Object { $_ -match "Zira" } | Select-Object -First 1
$david = $voices | Where-Object { $_ -match "David" } | Select-Object -First 1
if ($zira) { $want += $zira }
if ($david) { $want += $david }
if ($want.Count -eq 0) { $want = @($voices | Select-Object -First 1) }

$fmt = New-Object System.Speech.AudioFormat.SpeechAudioFormatInfo(16000, [System.Speech.AudioFormat.AudioBitsPerSample]::Sixteen, [System.Speech.AudioFormat.AudioChannel]::Mono)

foreach ($v in $want) {
    $synth.SelectVoice($v)
    $tag = if ($v -match "Zira") { "zira" } elseif ($v -match "David") { "david" } else { "v0" }
    foreach ($p in $probes) {
        $path = Join-Path $out ("{0}__{1}.wav" -f $p.slug, $tag)
        $synth.SetOutputToWaveFile($path, $fmt)
        $synth.Rate = 0
        $synth.Speak($p.text)
        $synth.SetOutputToNull()
    }
    Write-Host "voice $tag done"
}
$synth.Dispose()
# manifest: slug -> spoken text (the harness needs the intended query)
$probes | ForEach-Object { "{0}`t{1}" -f $_.slug, $_.text } | Set-Content -Encoding UTF8 (Join-Path $out "manifest.tsv")
Write-Host "wrote $((Get-ChildItem $out -Filter *.wav).Count) wavs"
