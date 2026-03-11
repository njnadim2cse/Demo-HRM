{
    'name': 'Attendance Custom Settings',
    'version': '19.0.1.0.0',
    'category': 'Human Resources/Attendances',
    'summary': 'Pre Check-In Tolerance, Late Check-Out Block with Punishment Hours',
    'author': 'Custom Development',
    'depends': ['hr_attendance'],
    'data': [
        'security/ir.model.access.csv',
        'views/res_config_settings_views.xml',
        'views/hr_attendance_views.xml',
    ],
    'installable': True,
    'auto_install': False,
    'license': 'LGPL-3',
}
