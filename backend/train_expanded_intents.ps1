$ErrorActionPreference = "Stop"
$Backend = Split-Path -Parent $MyInvocation.MyCommand.Path
Set-Location $Backend
$Python = Join-Path $Backend "venv\Scripts\python.exe"
if (-not (Test-Path $Python)) { throw "Backend venv not found: $Python" }

Write-Host "Installing dataset download dependencies..."
& $Python -m pip install "datasets>=2.18.0,<4.0.0" "kagglehub>=0.3.0"
if ($LASTEXITCODE -ne 0) { throw "Dependency installation failed." }

Write-Host "Downloading and preparing domain datasets..."
$Args = @((Join-Path $Backend "data\prepare_domain_intent_datasets.py"))
if ($env:INCLUDE_KAGGLE -eq "1") { $Args += "--include-kaggle" }
& $Python @Args
if ($LASTEXITCODE -ne 0) { throw "Dataset preparation failed. Existing models remain unchanged." }

Write-Host "Training existing complaint-intent BERT..."
$env:INTENT_DATASET_PATH = Join-Path $Backend "data\intent_dataset_expanded.csv"
& $Python (Join-Path $Backend "ai_models\train_intent_classifier.py")
if ($LASTEXITCODE -ne 0) { throw "Complaint-intent BERT training failed." }

Write-Host "Training existing first-level BERT..."
$env:FIRST_LEVEL_DATASET_PATH = Join-Path $Backend "data\first_level_dataset_expanded.csv"
& $Python (Join-Path $Backend "ai_models\train_first_level_classifier.py")
if ($LASTEXITCODE -ne 0) { throw "First-level BERT training failed." }

Remove-Item Env:INTENT_DATASET_PATH -ErrorAction SilentlyContinue
Remove-Item Env:FIRST_LEVEL_DATASET_PATH -ErrorAction SilentlyContinue
Write-Host "Both existing BERT models have been trained and promoted."
