"""
Healthcare IT Support - Log Analysis Module
Automatically detects critical incidents from system logs
"""

import re
from collections import defaultdict
from datetime import datetime
from typing import Dict, List, Optional


class LogAnalyzer:
    """Analyzes system logs to detect critical incidents affecting patient care"""

    # Critical patterns that affect patient care systems
    CRITICAL_PATTERNS = {
        'database_down': {
            'pattern': r'(ORA-\d+|SQL.*connection.*failed|Database.*unavailable)',
            'severity': 'CRITICAL',
            'category': 'Database'
        },
        'network_failure': {
            'pattern': r'(Network.*unreachable|\btimed?[ -]?out\b|Connection.*refused)',
            'severity': 'CRITICAL',
            'category': 'Network'
        },
        'service_crash': {
            'pattern': r'(Service.*terminated|Application.*crashed|Unexpected.*shutdown)',
            'severity': 'CRITICAL',
            'category': 'Service'
        },
        'disk_full': {
            'pattern': r'(Disk.*full|No space left|Storage.*exceeded)',
            'severity': 'HIGH',
            'category': 'Storage'
        },
        'authentication_failure': {
            'pattern': r'(Authentication failed|Login denied|Access denied)',
            'severity': 'MEDIUM',
            'category': 'Security'
        },
        'pacs_error': {
            'pattern': r'(PACS.*error|RIS.*failure|Imaging.*unavailable)',
            'severity': 'CRITICAL',
            'category': 'PACS/RIS'
        },
        'memory_issue': {
            'pattern': r'(Out of memory|Memory.*exhausted|Heap.*overflow)',
            'severity': 'HIGH',
            'category': 'Memory'
        }
    }

    def __init__(self, log_file: Optional[str] = None):
        self.log_file = log_file
        self.incidents = []
        self.stats = defaultdict(int)

    def parse_logs(self, log_content: Optional[str] = None) -> List[Dict]:
        """
        Parse log file and detect critical incidents

        Args:
            log_content: Optional log content as string

        Returns:
            List of detected incidents with details
        """
        if log_content is None and self.log_file:
            try:
                with open(self.log_file, 'r', encoding='utf-8', errors='ignore') as f:
                    log_content = f.read()
            except Exception as e:
                return [{'error': f'Failed to read log file: {str(e)}'}]

        if not log_content:
            return []

        incidents = []
        self.stats = defaultdict(int)
        lines = log_content.split('\n')

        for line_num, line in enumerate(lines, 1):
            for incident_type, pattern_info in self.CRITICAL_PATTERNS.items():
                if re.search(pattern_info['pattern'], line, re.IGNORECASE):
                    incident = {
                        'incident_id': f"INC-{len(incidents)+1:05d}",
                        'timestamp': self._extract_timestamp(line),
                        'type': incident_type,
                        'severity': pattern_info['severity'],
                        'category': pattern_info['category'],
                        'line_number': line_num,
                        'log_entry': line.strip(),
                        'patient_care_impact': pattern_info['severity'] == 'CRITICAL'
                    }
                    incidents.append(incident)
                    self.stats[pattern_info['severity']] += 1
                    break

        self.incidents = incidents
        return incidents

    def _extract_timestamp(self, log_line: str) -> str:
        """Extract timestamp from log line or use current time"""
        # Common log timestamp patterns
        timestamp_patterns = [
            r'\d{4}-\d{2}-\d{2}\s+\d{2}:\d{2}:\d{2}',  # 2025-12-13 09:30:45
            r'\d{2}/\d{2}/\d{4}\s+\d{2}:\d{2}:\d{2}',  # 12/13/2025 09:30:45
        ]

        for pattern in timestamp_patterns:
            match = re.search(pattern, log_line)
            if match:
                return match.group()

        return datetime.now().strftime('%Y-%m-%d %H:%M:%S')

    def get_statistics(self) -> Dict:
        """Get analysis statistics"""
        return {
            'total_incidents': len(self.incidents),
            'by_severity': dict(self.stats),
            'patient_care_critical': sum(1 for i in self.incidents if i.get('patient_care_impact')),
            'categories': self._count_by_category()
        }

    def _count_by_category(self) -> Dict:
        """Count incidents by category"""
        categories = defaultdict(int)
        for incident in self.incidents:
            categories[incident['category']] += 1
        return dict(categories)

    def get_critical_incidents(self) -> List[Dict]:
        """Return only critical incidents affecting patient care"""
        return [i for i in self.incidents if i['severity'] == 'CRITICAL']


if __name__ == "__main__":
    # Demo usage
    sample_log = """
2025-12-13 09:30:45 ERROR: ORA-12514: TNS:listener does not currently know of service
2025-12-13 09:31:12 WARNING: Disk space on /data is 95% full
2025-12-13 09:32:01 CRITICAL: PACS Service terminated unexpectedly
2025-12-13 09:32:30 ERROR: Network connection timeout to RIS server
2025-12-13 09:33:15 INFO: System backup completed successfully
    """

    analyzer = LogAnalyzer()
    incidents = analyzer.parse_logs(sample_log)

    print(f"Detected {len(incidents)} incidents:")
    for incident in incidents:
        print(f"  [{incident['severity']}] {incident['type']} - {incident['category']}")

    print(f"\nStatistics: {analyzer.get_statistics()}")