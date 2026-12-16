$ErrorActionPreference = 'Stop'

try {
    foreach ($serviceName in 'BELCyberNOCFrontend', 'BELCyberNOCBackend') {
        $service = Get-Service -Name $serviceName -ErrorAction SilentlyContinue
        if ($service -and $service.Status -ne 'Stopped') {
            Stop-Service -Name $serviceName -Force
            (Get-Service -Name $serviceName).WaitForStatus('Stopped', [TimeSpan]::FromSeconds(20))
        }
    }

    $targets = Get-CimInstance Win32_Process | Where-Object {
        $_.Name -in 'BEL CyberNOC.exe', 'CyberNOCBackend.exe'
    }

    foreach ($process in $targets) {
        Stop-Process -Id $process.ProcessId -Force
    }

    exit 0
}
catch {
    [Console]::Error.WriteLine($_.Exception.Message)
    exit 1
}
